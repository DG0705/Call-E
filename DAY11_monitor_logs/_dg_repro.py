import asyncio, os, traceback
from voice_service.config import load_stt_settings
from voice_service.factory import STTProviderFactory

s = load_stt_settings()
print("provider=", os.getenv("VOICE_STT_PROVIDER"), "streaming_enabled=", s.streaming_enabled,
      "model=", s.deepgram_model, "lang=", s.deepgram_language)
print("default_keywords=", s.deepgram_keywords)
tk = dict(s.deepgram_tenant_keywords or {})
kaari = tk.get("kaari-planters")
print("tenant 'kaari-planters' keywords count=", (len(kaari) if kaari else 0))
if kaari:
    print("kaari keywords sample=", list(kaari)[:8])

async def attempt(label, keywords):
    prov = STTProviderFactory.create_streaming(s, endpointing_ms=400)
    if prov is None:
        print(label, "-> provider is None (streaming disabled)"); return
    try:
        sess = prov.open_stream(keywords=keywords)
        # show the URL minus any secret (URL has no key; key is in header)
        print(label, "URL=", sess._url[:220])
        await asyncio.wait_for(sess.start(), timeout=15)
        print(label, "-> START OK (connected)")
        await sess.close()
    except Exception as exc:
        print(label, "-> FAILED:", type(exc).__name__, str(exc)[:200])
        cause = exc.__cause__
        depth = 0
        while cause is not None and depth < 5:
            print("   cause[%d]:" % depth, type(cause).__name__, str(cause)[:300])
            cause = cause.__cause__; depth += 1
        # websockets handshake errors carry the HTTP response
        for attr in ("response", "status_code", "status"):
            if hasattr(exc, attr):
                print("   exc.%s=" % attr, getattr(exc, attr))

async def main():
    await attempt("NO_KEYWORDS", None)
    await attempt("KAARI_KEYWORDS", kaari)

asyncio.run(main())
