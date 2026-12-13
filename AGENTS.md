# BotKopain - Luanti Mod Development Guide

## Overview
BotKopain is a French-speaking AI bot for Luanti (formerly Minetest). It uses the containerized service `botkopain-rag` (SQLite FTS5 RAG over BotKopain_DocFR + llama.cpp LLM) for intelligent chat responses. It also includes a death coordinate search service (Bones). NOTE: the `botkopain-rag` service source lives in the pivertIaC repo (`docker/botkopain-rag/`), NOT in this mod repo.

## Build/Test Commands
**No build process** - This is a Lua mod that runs directly in Luanti.

### Testing Commands (in-game chat)
```
/bkstatus          # Check AI service (botkopain-rag), LLM and session status
/bktest            # Test the AI service round trip (requires server privs)
/bkdebug on|off    # Enable/disable debug logging
/bkdiag            # Diagnose tools and HTTP service
/bktesttools       # Test death coordinate search
/bktestextract     # Test player name extraction from messages
```

### Syntax check (no Luanti needed)
Validate Lua syntax with `luac5.1 -p` via an Alpine container (the Luanti Lua version):
```bash
docker run --rm -v "$PWD":/mod:ro alpine sh -c 'apk add -q lua5.1 && luac5.1 -p /mod/*.lua'
```
This only checks syntax — always complete with an in-game test (see above).

### Crash lessons (prod) — apply to every new handler
- **Wrap tool action handlers in `pcall`** so a runtime error degrades into a French error
  message instead of a `ServerError` that kills the server. A single unguarded error in an
  async HTTP callback crashed prod once — every handler that touches game state or parses
  service responses must be `pcall`-protected.
- **Declare `local` helpers before the code that references them.** In Lua a `local` is visible
  only from its declaration line onward; a forward reference silently reads as `nil` and crashes
  at call time (the prod crash: `attempt to call a nil value` on a local function used above its
  declaration). Order: helpers first, then registration.

### Development Testing
- Start Luanti server with this mod in the `mods/` directory
- Ensure `secure.http_mods = botkopain` in minetest.conf
- Test commands require appropriate privileges (`botkopain` or `botkopain_admin`)

## Code Style Guidelines

### Language & Structure
- **Language**: Lua 5.1 (Luanti's Lua version)
- **Encoding**: UTF-8 (French text support required)
- **Line endings**: Unix (LF)
- **Indentation**: 4 spaces (no tabs)

### Naming Conventions
- **Functions**: `snake_case` (e.g., `get_player_info`, `process_ai_request`)
- **Variables**: `snake_case` (e.g., `player_name`, `chat_history`)
- **Constants**: `UPPER_SNAKE_CASE` (e.g., `EDENAI_API_KEY`)
- **Modules**: `lowercase` (e.g., `ai_client`, `tools`)
- **Chat commands**: Prefix with `bk` (e.g., `/bkstatus`, `/bkdebug`)

### Error Handling
- Use `minetest.log()` for logging with appropriate levels:
  - `minetest.log("action", "...")` for normal operations
  - `minetest.log("warning", "...")` for non-critical issues
  - `minetest.log("error", "...")` for critical errors
- Always check HTTP API availability before making requests
- Provide user-friendly error messages in French

### Code Organization
- **init.lua**: Main entry point, chat handling, commands
- **ai_client.lua**: HTTP client for the botkopain-rag AI service (RAG + LLM)
- **tools_http_fixed.lua**: HTTP tools for death coordinate search
- **areas_tools.lua**: AI tool actions `create_area` / `request_remove_area` — on-demand areas, two-step removal confirmed with `oui <code>`, owner-only, 17³ max, 3 areas/player, 30 s cooldown
- **readbooks.lua**: Book export functionality
- **bookplayer_manager.lua**: Player management for book extraction

### API Usage
- Use `minetest.request_http_api()` to get HTTP access
- Check `secure.http_mods` configuration
- Register privileges with `minetest.register_privilege()`
- Register chat commands with `minetest.register_chatcommand()`

### French Language Requirements
- All user-facing messages MUST be in French
- Bot responses must be in French (enforced by the persona in pivertIaC `docker/botkopain-rag/prompts/persona.md`)
- Use proper French punctuation and accents

### Configuration
Required in `minetest.conf`:
```ini
secure.http_mods = botkopain
botkopain_ai_url = http://127.0.0.1:5001   # prod: http://botkopain-rag:5001
```

### Key Patterns
- Callback-based async handling for HTTP requests
- Session-based chat history (public/private separation; LLM history lives in the AI service)
- Tool calling pattern for AI function integration
- Debug mode toggle for development

## Dependencies
- `default` mod (specified in mod.conf)
- HTTP API (must be enabled in minetest.conf)
- botkopain-rag service running (source + ops: pivertIaC `docker/botkopain-rag/` + `k8s/luanti/RUNBOOK-BOTKOPAIN.md`; prod LLM_API_KEY: k8s Secret `botkopain-rag-llm`)
- External Python service (for death coordinate search - optional)