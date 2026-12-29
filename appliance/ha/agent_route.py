"""Optional loopback-only TCP route for a co-located Linux test agent.
TLS stays end-to-end. Only new connections choose a route. No HTTP replay.
"""
import asyncio
import ipaddress
import json
from pathlib import Path
import ssl
import sys
import uuid


def select(probes):
    matches = [index for index, ok in enumerate(probes) if ok]
    return matches[0] if len(matches) == 1 else None


async def probe(host, site, context):
    writer = None
    try:
        async with asyncio.timeout(2):
            reader, writer = await asyncio.open_connection(host, 443, ssl=context, server_hostname=host)
            writer.write((f"GET /api/v1/ha/route/{site}/agents HTTP/1.1\r\n"
                          f"Host: {host}\r\nConnection: close\r\n\r\n").encode("ascii"))
            await writer.drain()
            return (await reader.readline()).split()[1:2] == [b"204"]
    except (OSError, ValueError, TimeoutError):
        return False
    finally:
        if writer:
            writer.close()


async def bridge(client, upstream, remote, downstream, idle=300):
    """Keep a moving idle deadline shared by both directions of the tunnel."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + idle

    async def pipe(reader, writer):
        nonlocal deadline
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
            deadline = loop.time() + idle

    tasks = [asyncio.create_task(pipe(client, upstream)),
             asyncio.create_task(pipe(remote, downstream))]
    try:
        while (remaining := deadline - loop.time()) > 0:
            done, _ = await asyncio.wait(tasks, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if done:
                return
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve(config):
    site = uuid.UUID(config["site"])
    controllers = [str(ipaddress.IPv4Address(h)) for h in config["controllers"]]
    endpoints = [str(ipaddress.IPv4Address(h)) for h in config["endpoints"]]
    if (len(controllers) != 2 or len(endpoints) != 2
            or len(set(controllers+endpoints)) != 4):
        raise ValueError("Require two distinct controllers and two collector endpoints")
    context = ssl.create_default_context(cafile=config["ca"])
    capacity = asyncio.Semaphore(32)

    async def handle(client, downstream):
        upstream = None

        try:
            if capacity.locked():
                return
            async with capacity:
                picked = select(await asyncio.gather(*(probe(h,site,context) for h in controllers)))
                if picked is None:
                    return
                async with asyncio.timeout(3):
                    remote, upstream = await asyncio.open_connection(endpoints[picked],443)
                await bridge(client, upstream, remote, downstream)
        except (OSError, TimeoutError):
            pass
        finally:
            if upstream:
                upstream.close()
            downstream.close()

    server = await asyncio.start_server(handle,"127.0.0.1",19443)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve(json.loads(Path(sys.argv[1]).read_text())))
