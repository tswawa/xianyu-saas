"""Bounded HTTPS for shop-selected fulfillment. No platform cookies, proxies or redirects."""
import asyncio
import hashlib
import ipaddress
import json
import re
import socket
import ssl
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

MAX_IMAGE = 4 * 1024 * 1024
MAX_RESPONSE = 16384
MAX_TEXT = 4096


def require(ok):
    if not ok:
        raise ValueError("invalid remote delivery")


def endpoint(value):
    require(isinstance(value, str) and len(value) <= 2048 and value.startswith("https://")
            and value.isascii() and value.isprintable() and not re.search(r"[\\ #]", value))
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    require(parsed.netloc.lower() in (host, host + ":443") and len(host) <= 253
            and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
            and not host.endswith((".local", ".localhost", ".internal", ".lan", ".home", ".arpa", ".onion")))
    return host, (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")


def public_address(value):
    address = ipaddress.ip_address(value)
    if not address.is_global or address.is_multicast or address.is_reserved or address.is_link_local:
        return False
    if address.version == 6:
        return (address in ipaddress.ip_network("2000::/3") and not address.sixtofour
                and not address.teredo and not address.ipv4_mapped and not address.scope_id)
    return str(address) != "168.63.129.16"  # Azure virtual platform address


async def _response(reader, maximum):
    header = await reader.readuntil(b"\r\n\r\n")
    require(len(header) <= 16384)
    status, *fields = header[:-4].split(b"\r\n")
    require(re.fullmatch(rb"HTTP/1\.[01] 200(?: [^\r\n]*)?", status))
    headers = {}
    for field in fields:
        name, sep, value = field.partition(b":")
        name = name.lower()
        require(sep and re.fullmatch(rb"[a-z0-9_-]+", name))
        if name in {b"content-type", b"content-length", b"transfer-encoding", b"content-encoding"}:
            require(name not in headers)
            headers[name] = value.strip().lower()
    require(headers.get(b"content-encoding", b"identity") == b"identity")
    mime = headers.get(b"content-type", b"").split(b";", 1)[0].strip()
    length = headers.get(b"content-length")
    if b"transfer-encoding" in headers:
        require(length is None and headers[b"transfer-encoding"] == b"chunked")
        body = bytearray()
        for _ in range(4096):
            size = await reader.readuntil(b"\r\n")
            require(re.fullmatch(rb"[a-fA-F0-9]{1,8}\r\n", size))
            count = int(size, 16)
            require(len(body) + count <= maximum)
            body.extend(await reader.readexactly(count))
            require(await reader.readexactly(2) == b"\r\n")
            if not count:
                return mime, bytes(body)
        raise ValueError("too many chunks")
    require(length and length.isdigit() and len(length) <= 8 and 0 < int(length) <= maximum)
    return mime, await reader.readexactly(int(length))


async def _request(url, *, body=None, key=None):
    host, target = endpoint(url)
    answers = await asyncio.get_running_loop().getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM)
    require(answers and all(public_address(a[4][0]) for a in answers))
    # No second lookup: the numeric peer is pinned, TLS still verifies the DNS name.
    peer = answers[0][4][0]
    reader, writer = await asyncio.open_connection(peer, 443, ssl=ssl.create_default_context(),
                                                    server_hostname=host, limit=16384)
    try:
        method = "GET" if body is None else "POST"
        headers = [f"{method} {target} HTTP/1.1", f"Host: {host}", "Connection: close", "Accept-Encoding: identity"]
        if body is not None:
            require(re.fullmatch("[0-9a-f]{64}", key))
            headers += ["Content-Type: application/json", f"Idempotency-Key: {key}", f"Content-Length: {len(body)}"]
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + (body or b""))
        await writer.drain()
        return await _response(reader, MAX_IMAGE if body is None else MAX_RESPONSE)
    finally:
        writer.close()


def _json_text(pairs):
    require(len(pairs) == 1 and pairs[0][0] == "text" and isinstance(pairs[0][1], str))
    return dict(pairs)


def response_text(mime, data):
    require(len(data) <= MAX_RESPONSE and mime in (b"text/plain", b"application/json"))
    text = data.decode("utf-8")
    if mime == b"application/json":
        obj = json.loads(text, object_pairs_hook=_json_text)
        require(isinstance(obj, dict))
        text = obj["text"]
    require(0 < len(text.strip()) <= MAX_TEXT and all(c.isprintable() or c in "\r\n\t" for c in text))
    return text.strip()


def image_suffix(mime, data):
    require(0 < len(data) <= MAX_IMAGE)
    if mime == b"image/png":
        require(data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") and data.endswith(b"IEND\xaeB`\x82"))
        width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        suffix = ".png"
    else:
        require(mime == b"image/jpeg" and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"))
        pos = 2
        while pos + 9 <= len(data):
            require(data[pos] == 255)
            size = int.from_bytes(data[pos + 2:pos + 4], "big")
            require(2 <= size <= len(data) - pos - 2)
            if data[pos + 1] in (192, 193, 194):
                height = int.from_bytes(data[pos + 5:pos + 7], "big")
                width = int.from_bytes(data[pos + 7:pos + 9], "big")
                break
            pos += size + 2
        else:
            raise ValueError("missing JPEG dimensions")
        suffix = ".jpg"
    require(0 < width <= 8192 and 0 < height <= 8192 and width * height <= 24000000)
    return suffix


def _upload(upload, suffix, data):
    # Own the private temporary file inside the thread even if the task is cancelled.
    with tempfile.TemporaryDirectory(prefix="delivery-") as folder:
        path = Path(folder) / ("image" + suffix)
        path.write_bytes(data)
        return upload(str(path))


async def fetch(config, order, detail, upload):
    if config["delivery"] == "api":
        key = hashlib.sha256(("fulfillment:" + order.key).encode()).hexdigest()
        body = json.dumps({"order_key": key, "item_id": order.item_id, "quantity": order.quantity,
                           "sku_id": detail.get("sku_id", ""), "sku_name": detail.get("sku_name", "")}).encode()
        mime, data = await asyncio.wait_for(_request(config["url"], body=body, key=key), 10)
        return response_text(mime, data)
    mime, data = await asyncio.wait_for(_request(config["url"]), 10)
    suffix = image_suffix(mime, data)
    return await asyncio.wait_for(asyncio.to_thread(_upload, upload, suffix, data), 30)
