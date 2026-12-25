"""Windows relay for the CQU model endpoint; does not terminate TLS."""

import argparse
import asyncio
from contextlib import suppress

TARGET = "tokens.cqu.edu.cn"
PORT = 443
AUTHORITY = f"{TARGET}:{PORT}"


async def pipe(reader, writer):
    while data := await asyncio.wait_for(reader.read(65536), timeout=600):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def handle(reader, writer, slots):
    upstream = None
    try:
        if slots.locked():
            writer.write(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        async with slots:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            line = header.split(b"\r\n", 1)[0].split()
            if (len(line) != 3 or line[0] != b"CONNECT"
                    or line[1].lower() != AUTHORITY.encode("ascii")
                    or line[2] not in (b"HTTP/1.0", b"HTTP/1.1")):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            try:
                upstream_reader, upstream = await asyncio.wait_for(
                    asyncio.open_connection(TARGET, PORT), timeout=8
                )
            except (OSError, TimeoutError):
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            pipes = [asyncio.create_task(pipe(reader, upstream)),
                     asyncio.create_task(pipe(upstream_reader, writer))]
            try:
                await asyncio.gather(*pipes)
            finally:
                for task in pipes:
                    task.cancel()
                await asyncio.gather(*pipes, return_exceptions=True)
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        for stream in (upstream, writer):
            if stream is not None:
                stream.close()
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(stream.wait_closed(), timeout=2)


async def serve(bind, port):
    slots = asyncio.Semaphore(16)
    server = await asyncio.start_server(lambda r, w: handle(r, w, slots), bind, port, limit=8192)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CQU-only HTTPS CONNECT relay")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9444)
    args = parser.parse_args()
    asyncio.run(serve(args.bind, args.port))
