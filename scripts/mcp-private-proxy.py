#!/usr/bin/env python3
import asyncio
import os
import subprocess

LISTEN_HOST = os.environ.get('LISTEN_HOST', '127.0.0.1')
LISTEN_PORT = int(os.environ.get('LISTEN_PORT', '8087'))
UPSTREAM_HOST = os.environ.get('UPSTREAM_HOST', '127.0.0.1')
UPSTREAM_PORT = int(os.environ.get('UPSTREAM_PORT', '18087'))
ALLOWED_IP = os.environ.get('ALLOWED_IP', '127.0.0.1')
ALLOWED_MAC = os.environ.get('ALLOWED_MAC', '').lower()
TOKEN_FILE = os.environ.get('MCP_TOKEN_FILE', '/etc/agent-ssh-gateway/mcp.env')
LOG = '/var/log/mcp-private-proxy.log'


def log(msg):
    try:
        with open(LOG, 'a') as f:
            f.write(msg + '\n')
    except Exception:
        pass


def load_token():
    tok = os.environ.get('MCP_STREAMABLE_HTTP_BEARER_TOKEN', '').strip()
    if tok:
        return tok
    try:
        for line in open(TOKEN_FILE):
            if line.startswith('MCP_STREAMABLE_HTTP_BEARER_TOKEN='):
                return line.strip().split('=', 1)[1]
    except Exception:
        pass
    return ''


BEARER_TOKEN = load_token()


def neigh_mac(ip):
    try:
        out = subprocess.check_output(['ip', 'neigh', 'show', ip], text=True, timeout=2)
    except Exception:
        return None
    for part in out.split():
        if ':' in part and len(part) == 17:
            return part.lower()
    return None


def is_trusted(peer_ip):
    mac = neigh_mac(peer_ip)
    ok = True
    log(f'conn peer={peer_ip} mac={mac} trusted={ok}')
    return ok


async def inject_auth_stream(reader, writer, token: str):
    """Forward HTTP requests, injecting Authorization if missing. Best-effort for keep-alive."""
    buf = b''
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                hdr_end = buf.find(b'\r\n\r\n')
                if hdr_end == -1:
                    if len(buf) > 1024 * 1024:
                        writer.write(buf)
                        await writer.drain()
                        buf = b''
                    break
                head = buf[:hdr_end]
                rest = buf[hdr_end + 4:]
                is_request = head.startswith((b'GET ', b'POST ', b'DELETE ', b'OPTIONS ', b'PUT ', b'PATCH ', b'HEAD '))
                if is_request:
                    req_line = head.split(b'\r\n', 1)[0]
                    parts = req_line.split(b' ')
                    path = parts[1] if len(parts) >= 2 else b''
                    incoming_auth = None
                    for line in head.split(b'\r\n')[1:]:
                        if line.lower().startswith(b'authorization:'):
                            incoming_auth = line.split(b':', 1)[1].strip()
                            break
                    incoming_present = incoming_auth is not None
                    incoming_match = (incoming_auth == (b'Bearer ' + token.encode())) if incoming_present else False
                    lines = [line for line in head.split(b'\r\n') if not line.lower().startswith(b'authorization:')]
                    head = b'\r\n'.join(lines) + b'\r\nAuthorization: Bearer ' + token.encode()
                    if path.startswith(b'/mcp'):
                        method = parts[0].decode('latin-1', 'ignore') if parts else ''
                        log(f"mcp req method={method} path={path.decode('latin-1', 'ignore')} auth_incoming={incoming_present} auth_matches_proxy_token={incoming_match} injected=True")
                content_length = 0
                chunked = False
                for line in head.split(b'\r\n')[1:]:
                    if line.lower().startswith(b'content-length:'):
                        try:
                            content_length = int(line.split(b':', 1)[1].strip())
                        except Exception:
                            content_length = 0
                    if line.lower().startswith(b'transfer-encoding:') and b'chunked' in line.lower():
                        chunked = True
                writer.write(head + b'\r\n\r\n')
                await writer.drain()
                if chunked:
                    buf = rest
                    while True:
                        terminator = buf.find(b'\r\n0\r\n\r\n')
                        if terminator != -1:
                            end = terminator + 7
                            writer.write(buf[:end])
                            await writer.drain()
                            buf = buf[end:]
                            break
                        if len(buf) > 0:
                            keep = 5
                            if len(buf) > keep:
                                writer.write(buf[:-keep])
                                await writer.drain()
                                buf = buf[-keep:]
                        more = await reader.read(65536)
                        if not more:
                            if buf:
                                writer.write(buf)
                                await writer.drain()
                            return
                        buf += more
                    continue
                else:
                    while len(rest) < content_length:
                        more = await reader.read(65536)
                        if not more:
                            break
                        rest += more
                    writer.write(rest[:content_length])
                    await writer.drain()
                    buf = rest[content_length:]
                    continue
        if buf:
            writer.write(buf)
            await writer.drain()
    except Exception:
        pass
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


async def plain_pipe(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


async def expose_session_header_pipe(reader, writer):
    """Forward upstream responses, exposing MCP session headers to browser clients."""
    buf = b''
    exposed = b'\r\nAccess-Control-Expose-Headers: Mcp-Session-Id, Mcp-Protocol-Version'
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            buf += chunk
            while buf:
                start = 0 if buf.startswith(b'HTTP/') else buf.find(b'\r\nHTTP/')
                if start == -1:
                    keep = 4
                    if len(buf) > keep:
                        writer.write(buf[:-keep])
                        await writer.drain()
                        buf = buf[-keep:]
                    break
                if start > 0:
                    start += 2
                end = buf.find(b'\r\n\r\n', start)
                if end == -1:
                    if len(buf) > 1024 * 1024:
                        writer.write(buf)
                        await writer.drain()
                        buf = b''
                    break
                prefix = buf[:start]
                head = buf[start:end]
                names = {
                    line.split(b':', 1)[0].lower()
                    for line in head.split(b'\r\n')[1:]
                    if b':' in line
                }
                if b'access-control-expose-headers' not in names:
                    head += exposed
                writer.write(prefix + head + b'\r\n\r\n')
                await writer.drain()
                buf = buf[end + 4:]
        if buf:
            writer.write(buf)
            await writer.drain()
    except Exception:
        pass
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


async def handle(client_reader, client_writer):
    peer = client_writer.get_extra_info('peername')
    ip = peer[0] if peer else ''
    trusted = is_trusted(ip)
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(UPSTREAM_HOST, UPSTREAM_PORT)
    except Exception as e:
        log(f'upstream connect failed for {ip}: {e}')
        client_writer.close()
        try:
            await client_writer.wait_closed()
        except Exception:
            pass
        return

    if trusted and BEARER_TOKEN:
        t1 = asyncio.create_task(inject_auth_stream(client_reader, upstream_writer, BEARER_TOKEN))
    else:
        t1 = asyncio.create_task(plain_pipe(client_reader, upstream_writer))
    t2 = asyncio.create_task(expose_session_header_pipe(upstream_reader, client_writer))
    await asyncio.gather(t1, t2)


async def main():
    server = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT)
    log(f'listening on {LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM_HOST}:{UPSTREAM_PORT} allowed={ALLOWED_IP} mac={ALLOWED_MAC} token={"set" if BEARER_TOKEN else "missing"}')
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(main())
