FROM python:3.11-slim
WORKDIR /app
COPY . .

# Editable, not a plain install. workflow_path() and PROFILES_DIR resolve
# workflows/ and profiles/ relative to the autornd package directory, and
# neither ships inside the package — they are repo files the operator edits.
# A relocating install therefore leaves both pointing at paths that do not
# exist; editable keeps one copy of the tree at /app and both resolve.
#
# pyproject.toml is now the only dependency manifest. The dev extra is
# deliberately omitted, so no test framework reaches the image — installing
# from the old requirements.txt put pytest and pytest-asyncio in production.
RUN pip install --no-cache-dir -e .

# Not root (audit of 2026-12-06, F8). The server, the SQLite file, the
# knowledge store and run memory all live under /app, so the account owns
# /app and nothing else; a fault in the server or in a dependency then
# reaches only that, not the image.
RUN useradd --system --create-home --uid 10001 autornd \
    && chown -R autornd:autornd /app
USER autornd

# The orchestrator asks the same question CI does. /api/health is served to
# every caller (Ruling D45), and the slim image has no curl, so Python asks.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8100/api/health', timeout=4)"

# Published on every interface, so the loopback rule is what stands between
# this port and a caller spending the owner's credits: with neither API_KEY
# nor JWT_SECRET in the environment, remote requests are refused with 403
# and a sentence naming the fix, and only /api/health is served (Ruling D45).
EXPOSE 8100
CMD ["uvicorn", "autornd.main:app", "--host", "0.0.0.0", "--port", "8100"]
