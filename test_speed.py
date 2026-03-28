import asyncio
import aiohttp
import time

URL = "https://dl2.mp3party.net/online/11377383.mp3"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://mp3party.net/"
}

async def download_normal():
    print("Normal download...")
    start = time.time()
    async with aiohttp.ClientSession() as session:
        async with session.get(URL, headers=HEADERS, allow_redirects=True) as resp:
            data = await resp.read()
    print(f"Normal download took {time.time() - start:.2f}s, size: {len(data)}")
    
async def download_chunked(num_chunks=4):
    print(f"Chunked download with {num_chunks} chunks...")
    start = time.time()
    async with aiohttp.ClientSession() as session:
        # Get size
        async with session.head(URL, headers=HEADERS, allow_redirects=True) as resp:
            size = int(resp.headers.get('Content-Length', 0))
            print(f"File size: {size}")
            
        if size == 0:
            return
            
        chunk_size = size // num_chunks
        tasks = []
        for i in range(num_chunks):
            begin = i * chunk_size
            end = begin + chunk_size - 1 if i < num_chunks - 1 else size - 1
            tasks.append(download_range(session, begin, end))
            
        parts = await asyncio.gather(*tasks)
        data = b"".join(parts)
    print(f"Chunked download took {time.time() - start:.2f}s, size: {len(data)}")

async def download_range(session, begin, end):
    headers = HEADERS.copy()
    headers['Range'] = f"bytes={begin}-{end}"
    async with session.get(URL, headers=headers, allow_redirects=True) as resp:
        return await resp.read()

async def main():
    await download_normal()
    await download_chunked(4)
    await download_chunked(8)

if __name__ == "__main__":
    asyncio.run(main())
