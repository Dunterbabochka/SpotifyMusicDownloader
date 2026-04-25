import asyncio
from api import api_fetch_playlist, PlaylistRequest

async def main():
    req = PlaylistRequest(url="https://open.spotify.com/playlist/20xEiEgEKZ91QYL0LnCIdx", fetch_mode="combo")
    try:
        res = await api_fetch_playlist(req)
        tracks = res["tracks"]
        for t in tracks:
            if "gooba" in t["title"].lower():
                print(f"Found GOOBA! ID: {t.get('id')}, Cover: {t.get('cover_url')}")
        
        # also print first 5 covers
        for i, t in enumerate(tracks[:5]):
            print(f"Track {i}: {t['title']}, ID: {t.get('id')}, Cover: {t.get('cover_url')}")
            
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    asyncio.run(main())
