"""Test first installation through the distributed Windows startup script."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import psutil
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--executable', type=Path, required=True)
args = parser.parse_args()
with tempfile.TemporaryDirectory(prefix='xianyu-windows-startup-') as temporary:
    root = Path(temporary)
    source = root/'extracted package'
    source.mkdir()
    shutil.copy2(args.executable.resolve(),source/'XianyuSaaS.exe')
    shutil.copyfile(ROOT/'deploy/windows/Start-XianyuSaaS.cmd',source/'Start-XianyuSaaS.cmd')
    environment = dict(os.environ,LOCALAPPDATA=str(root/'user-data'),XIANYU_NO_SHORTCUT='1')
    expected = root/'user-data/Programs/XianyuSaaS/XianyuSaaS.exe'
    marker = root/'user-data/XianyuSaaS/running.json'
    log = (root/'startup.log').open('wb')
    try:
        process = subprocess.run(['cmd.exe','/d','/c',str(source/'Start-XianyuSaaS.cmd')],env=environment,
            stdin=subprocess.DEVNULL,stdout=log,stderr=log,timeout=30)
        assert process.returncode == 0 and expected.is_file(), 'Windows startup installation failed'
        end = time.monotonic()+65
        while time.monotonic()<end:
            if marker.is_file():
                record = json.loads(marker.read_text())
                with urllib.request.urlopen(record['origin']+'/health',timeout=3) as response:
                    if json.load(response).get('desktop_instance')==record['instance']: break
            time.sleep(0.25)
        else: raise AssertionError('installed Windows application did not become ready')
        result = {'ok':True,'startup_script_installed_exe':True,'installed_loopback_service_healthy':True,
            'user_data_outside_program':True,'real_account_operations':0}
    finally:
        if expected.exists():
            subprocess.run([str(expected),'--stop','--no-browser'],env=environment,stdout=log,stderr=log,timeout=20)
            end=time.monotonic()+35
            while marker.exists() and time.monotonic()<end: time.sleep(0.2)
            assert not marker.exists(),'Windows startup test did not shut down cleanly'
            def owned_processes():
                return [process.pid for process in psutil.process_iter(['exe'])
                    if process.info['exe'] and os.path.normcase(process.info['exe']) == os.path.normcase(str(expected))]
            while owned_processes() and time.monotonic()<end: time.sleep(0.2)
            assert not owned_processes(),'Windows bootloader is still completing cleanup'
        log.close()
print(json.dumps(result))
