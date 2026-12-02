#!/usr/bin/env bash
set -euo pipefail

# Every path below (.env, scripts/…) is relative to the repo root.
cd "$(dirname "$0")"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
BOLD='\033[1m'
NC='\033[0m' # No Color

print_header() {
  echo ""
  echo -e "${BLUE}${BOLD}$1${NC}"
  echo -e "${BLUE}$(printf '=%.0s' $(seq 1 ${#1}))${NC}"
}

print_success() { echo -e "  ${GREEN}✓${NC} $1"; }
print_warning() { echo -e "  ${YELLOW}!${NC} $1"; }
print_error()   { echo -e "  ${RED}✗${NC} $1"; }

generate_password() {
  openssl rand -base64 24 | tr -d '/+=' | head -c 32
}

generate_hex_key() {
  openssl rand -hex 32
}

escape_sed() { printf '%s' "$1" | sed -e 's/[&/|\\]/\\&/g'; }

# Strip CR/LF from user-pasted input (common when copying tokens from the clipboard).
sanitize() { printf '%s' "${1//$'\r'/}" | tr -d '\n'; }

# Port allocation and every "does this clash with another bot on this host?"
# check live in scripts/instance_check.py (stdlib Python, reads Docker's state).
instance_check() { python3 scripts/instance_check.py "$@"; }

# KEY's value in .env as Compose reads it ("" when unset): quotes, inline
# comments, `export` and repeated keys are handled by the helper, not grep.
env_value() {
  [ -f "$ENV_FILE" ] || return 0
  instance_check --env "$ENV_FILE" get "$1"
}

# Ask for KEY: ask_value KEY DEFAULT HINT [secret]. Enter keeps the value already
# in .env (carried over from the previous .env on a re-run), else takes DEFAULT.
# A changed value is written to .env; a kept one leaves its line untouched.
# Sets ANSWER.
ask_value() {
  local key="$1" default="$2" hint="$3" hidden="${4:-}" current input
  current=$(env_value "$key")
  if [ -n "$current" ]; then
    hint="Enter to keep the current one"
  fi
  if [ -n "$hidden" ]; then
    read -rsp "  ${key}${hint:+ ($hint)}: " input
    echo
  else
    read -rp "  ${key}${hint:+ ($hint)}: " input
  fi
  input=$(sanitize "$input")
  if [ -z "$input" ] && [ -n "$current" ]; then
    ANSWER="$current"
    return 0
  fi
  ANSWER="${input:-$default}"
  if [ -n "$ANSWER" ]; then
    instance_check --env "$ENV_FILE" set "$key" "$ANSWER"
  fi
}

# Compare semantic versions with sort -V; returns 0 if $2 >= $3.
check_min_version() {
  local name="$1" current="$2" minimum="$3"
  if [ "$(printf '%s\n%s\n' "$minimum" "$current" | sort -V | head -n1)" != "$minimum" ]; then
    print_error "$name $current found, but $minimum+ required"
    MISSING+=("$name $minimum+")
    return 1
  fi
  return 0
}

ENV_FILE=".env"
ENV_EXAMPLE=".env.example"

# ── Instance check modes (no install, no prompts for secrets) ──
#   ./setup.sh --check         report clashes with other bots on this host
#   ./setup.sh --fix [--yes]   move clashing ports in the existing .env
#   ./setup.sh --update [--yes]  add settings new in .env.example to .env
case "${1:-}" in
  --check | --fix | --update)
    if ! command -v python3 &>/dev/null; then
      print_error "python3 not found"
      exit 69
    fi
    MODE="${1#--}"
    shift
    instance_check "$MODE" "$@" && exit 0 || exit $?
    ;;
  "") ;;
  *)
    echo "Usage: ./setup.sh [--check | --fix [--yes] | --update [--yes]]"
    exit 64
    ;;
esac

# ── Banner ──────────────────────────────────────────────
echo ""
echo -e "${BOLD}AI WhatsApp Agent — Setup${NC}"
echo "This script will configure your environment and install dependencies."
echo "Note: targets Linux (uses GNU sed). On macOS, configure .env manually."
echo ""

if [[ "$(uname)" == "Darwin" ]]; then
  print_error "macOS is not supported (script requires GNU sed). Configure .env manually."
  exit 1
fi

# ── 1. Check prerequisites ──────────────────────────────
print_header "Checking prerequisites"

MISSING=()

if command -v node &>/dev/null; then
  NODE_VER=$(node --version 2>&1 | sed 's/^v//')
  print_success "Node.js $(node --version)"
  check_min_version "Node.js" "$NODE_VER" "18.0.0" || true
else
  print_error "Node.js not found"
  MISSING+=("Node.js 18+ (https://nodejs.org)")
fi

if command -v pnpm &>/dev/null; then
  print_success "pnpm $(pnpm --version)"
else
  print_error "pnpm not found"
  MISSING+=("pnpm (npm install -g pnpm)")
fi

if command -v python3 &>/dev/null; then
  PY_VER=$(python3 --version 2>&1 | awk '{print $2}')
  print_success "Python $PY_VER"
  check_min_version "Python" "$PY_VER" "3.11.0" || true
else
  print_error "Python 3 not found"
  MISSING+=("Python 3.11+ (https://python.org)")
fi

if command -v uv &>/dev/null; then
  print_success "uv $(uv --version 2>&1 | awk '{print $2}')"
else
  print_error "uv not found"
  MISSING+=("uv (curl -LsSf https://astral.sh/uv/install.sh | sh)")
fi

if command -v openssl &>/dev/null; then
  print_success "openssl $(openssl version 2>&1 | awk '{print $2}')"
else
  print_error "openssl not found"
  MISSING+=("openssl (required for secret generation)")
fi

if command -v docker &>/dev/null; then
  print_success "Docker $(docker --version 2>&1 | awk '{print $3}' | tr -d ',')"
else
  print_warning "Docker not found (needed for production, not required for dev)"
fi

if [ ${#MISSING[@]} -gt 0 ]; then
  echo ""
  print_error "Missing required tools:"
  for tool in "${MISSING[@]}"; do
    echo "    - $tool"
  done
  echo ""
  echo "Install the missing tools and re-run this script."
  exit 1
fi

# ── 2. Create .env from template ────────────────────────
print_header "Environment configuration"

# Ports we couldn't free (declared here so the always-run final summary can read it).
PORT_ERRORS=()

# A first setup (no .env yet) is the only time the Compose project name may be
# changed automatically — see the project-name guard below.
FRESH_ENV=true
if [ -f "$ENV_FILE" ]; then
  FRESH_ENV=false
  echo ""
  echo -e "  ${YELLOW}A .env file already exists.${NC}"
  read -rp "  Overwrite it? (y/N): " OVERWRITE
  if [[ ! "$OVERWRITE" =~ ^[Yy]$ ]]; then
    print_warning "Keeping existing .env — skipping configuration"
    chmod 600 "$ENV_FILE" 2>/dev/null || true
    SKIP_ENV=true
    # Settings added to .env.example since this .env was made (a new provider
    # key, …): offer to append them; existing lines are never touched.
    NEW_KEYS=$(instance_check update --list 2>/dev/null | wc -l) || NEW_KEYS=0
    if [ "$NEW_KEYS" -gt 0 ]; then
      echo ""
      read -rp "  .env.example has $NEW_KEYS new setting(s). Add them now? (Y/n): " ADD_NEW
      if [[ ! "$ADD_NEW" =~ ^[Nn]$ ]]; then
        instance_check update --confirmed || true
      fi
    fi
    # Report-only: clashes with other bots on this host (ports, names, volumes).
    echo ""
    instance_check check | sed 's/^/  /' || true
  else
    SKIP_ENV=false
  fi
else
  SKIP_ENV=false
fi

if [ "$SKIP_ENV" = false ]; then
  if [ ! -f "$ENV_EXAMPLE" ]; then
    print_error ".env.example not found. Are you in the project root?"
    exit 1
  fi

  # Re-running over an existing .env: keep a byte copy (mode 600), then carry
  # its values into the fresh template — passwords, keys, whitelist, ports,
  # *_BIND, COMPOSE_PROJECT_NAME (dropping that one would switch the stack to
  # new, empty volumes) — so a re-run reconfigures instead of resetting. The
  # prompts below default to the carried values; DATABASE_URL is rebuilt.
  PREVIOUS_ENV=""
  OLD_SERVICE_NAME=""
  CURRENT_PORT_ARGS=()
  if [ -f "$ENV_FILE" ]; then
    PREVIOUS_ENV=$(instance_check --env "$ENV_FILE" backup)
    OLD_SERVICE_NAME=$(env_value SERVICE_NAME)
    if [[ ! "$OLD_SERVICE_NAME" =~ ^[a-z0-9]+([_-][a-z0-9]+)*$ ]]; then
      OLD_SERVICE_NAME=""
    fi
    for var in POSTGRES_PORT REDIS_PORT ADMINER_PORT AI_API_PORT WHATSAPP_API_PORT \
      WHATSAPP_CLOUD_PORT TELEGRAM_PORT WHISPER_PORT; do
      old_port=$(env_value "$var")
      if [ -n "$old_port" ]; then
        CURRENT_PORT_ARGS+=(--current "$var=$old_port")
      fi
    done
  fi

  cp "$ENV_EXAMPLE" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  print_success "Copied .env.example → .env (mode 600)"
  if [ -n "$PREVIOUS_ENV" ]; then
    print_success "Backed up the previous .env to $PREVIOUS_ENV"
    read -r KEPT APPENDED <<< "$(instance_check --env "$ENV_FILE" carry "$PREVIOUS_ENV" --skip DATABASE_URL)"
    print_success "Kept $KEPT customised value(s) from the previous .env"
    if [ "$APPENDED" -gt 0 ]; then
      print_warning "$APPENDED key(s) not in .env.example were kept at the end of .env"
    fi
  fi

  # Fail fast if .env.example is missing any key this script writes to —
  # otherwise sed substitutions silently no-op and the user ends up with a
  # half-configured .env only discovered at runtime.
  REQUIRED_KEYS=(
    POSTGRES_PASSWORD REDIS_PASSWORD GEMINI_API_KEY GEMINI_MODEL AI_API_KEY
    WHATSAPP_API_KEY DATABASE_URL GROQ_API_KEY LLAMA_CLOUD_API_KEY
    META_PHONE_NUMBER_ID META_ACCESS_TOKEN META_APP_SECRET META_WEBHOOK_VERIFY_TOKEN
    STT_PROVIDER WHISPER_MODEL WHISPER_TIMEOUT_SECONDS INSTALL_DOCLING
    TELEGRAM_BOT_TOKEN TELEGRAM_WEBHOOK_SECRET TELEGRAM_MODE
    LOGFIRE_TOKEN LOGFIRE_ENVIRONMENT
    SERVICE_NAME
    POSTGRES_PORT REDIS_PORT ADMINER_PORT AI_API_PORT WHISPER_PORT
    WHATSAPP_API_PORT WHATSAPP_CLOUD_PORT TELEGRAM_PORT
    WHATSAPP_CLIENT_URL WHATSAPP_CLOUD_CLIENT_URL TELEGRAM_CLIENT_URL
  )
  MISSING_KEYS=()
  for key in "${REQUIRED_KEYS[@]}"; do
    grep -q "^${key}=" "$ENV_EXAMPLE" || MISSING_KEYS+=("$key")
  done
  if [ ${#MISSING_KEYS[@]} -gt 0 ]; then
    print_error ".env.example is missing expected keys: ${MISSING_KEYS[*]}"
    print_error "Template drift detected — update .env.example or setup.sh"
    exit 1
  fi

  # ── Project identity & ports ──────────────────────────
  echo ""
  echo -e "  ${BOLD}Project identity${NC}"
  echo "  Names every Docker container (NAME-postgres, …), the network, and the"
  echo "  API image tag. Use lowercase letters, digits, '-' or '_'."
  echo ""
  DEFAULT_SERVICE_NAME="${OLD_SERVICE_NAME:-aiagent}"
  while true; do
    read -rp "  SERVICE_NAME (Enter for '$DEFAULT_SERVICE_NAME'): " SERVICE_NAME
    SERVICE_NAME=$(sanitize "${SERVICE_NAME:-$DEFAULT_SERVICE_NAME}")
    SERVICE_NAME=$(printf '%s' "$SERVICE_NAME" | tr '[:upper:]' '[:lower:]')
    # Words of a-z 0-9 joined by single '-' or '_': anything else (a trailing
    # '_', 'a__b') makes an invalid image name and fails at `compose up --build`.
    if [[ ! "$SERVICE_NAME" =~ ^[a-z0-9]+([_-][a-z0-9]+)*$ ]]; then
      print_error "Invalid name — lowercase letters/digits, joined by single '-' or '_'"
      continue
    fi
    # Refuse a name another compose project on this host already uses. Only an
    # ERROR line means "taken": a failing helper must not reject every name.
    NAME_STATUS=0
    NAME_REPORT=$(instance_check check-name "$SERVICE_NAME" 2>&1) || NAME_STATUS=$?
    NAME_TAKEN=false
    while IFS= read -r line; do
      case "$line" in
        ERROR\ *) print_error "${line#ERROR }"; NAME_TAKEN=true ;;
        WARN\ *) print_warning "${line#WARN }" ;;
      esac
    done <<< "$NAME_REPORT"
    if [ "$NAME_TAKEN" = true ]; then
      print_error "Choose another name"
      continue
    fi
    if [ "$NAME_STATUS" -ne 0 ]; then
      print_warning "Name check failed (exit $NAME_STATUS) — '$SERVICE_NAME' not verified; run ./setup.sh --check later"
    fi
    break
  done
  sed -i "s|^SERVICE_NAME=.*|SERVICE_NAME=$(escape_sed "$SERVICE_NAME")|" "$ENV_FILE"
  print_success "Service name set to '$SERVICE_NAME'"

  # ── Compose project name guard ────────────────────────
  # Volumes belong to the Compose project, named after this DIRECTORY. Two
  # checkouts in same-named directories would share database, WhatsApp session
  # and uploads. The name is only ever changed on a first setup, and only on a
  # yes: changing it on an existing deployment switches to empty volumes.
  GUARD_ARGS=(--candidate "$SERVICE_NAME")
  if [ "$FRESH_ENV" = true ]; then
    GUARD_ARGS+=(--fresh)
  fi
  GUARD_REPORT=$(instance_check project-guard "${GUARD_ARGS[@]}" || true)
  GUARD_STATUS=$(printf '%s\n' "$GUARD_REPORT" | head -n1)
  if [ "$GUARD_STATUS" = "OFFER" ] || [ "$GUARD_STATUS" = "REFUSE" ]; then
    echo ""
    while IFS= read -r line; do
      print_warning "$line"
    done <<< "$(printf '%s\n' "$GUARD_REPORT" | tail -n +2)"
  fi
  if [ "$GUARD_STATUS" = "OFFER" ]; then
    echo ""
    echo "  This looks like a first setup here. Answer 'n' if those volumes belong to"
    echo "  THIS checkout (its stack is just stopped) — 'y' would start with empty ones."
    while true; do
      read -rp "  Set COMPOSE_PROJECT_NAME=$SERVICE_NAME for this checkout? (y/n): " SET_PROJECT
      case "$SET_PROJECT" in
        [Yy])
          instance_check --env "$ENV_FILE" set COMPOSE_PROJECT_NAME "$SERVICE_NAME"
          print_success "Compose project name set to '$SERVICE_NAME'"
          break
          ;;
        [Nn])
          print_warning "Compose project name left as is"
          break
          ;;
      esac
    done
  fi

  # ── Port conflict detection ───────────────────────────
  # The .env value is the Docker host-published port (and, for the client *_PORT
  # vars, the local-dev bind port); containers stay pinned to canonical internal
  # ports in docker-compose.yml. A port is skipped when something listens on it,
  # when another compose project's container has it, or when a neighbouring
  # compose file declares it (a stopped stack, a profile not started yet). The
  # helper also syncs DATABASE_URL and the *_CLIENT_URL callbacks for local dev;
  # AI_API_URL stays at :8000 — the local API always binds 8000.
  echo ""
  echo -e "  ${BOLD}Port check${NC}"
  # Helper output, one line each: `PORT VAR from to` (from = the port carried
  # over from the previous .env, else the default), `ERROR VAR default`, `NOTE …`.
  PORT_CHANGES=0
  PORT_CHECK_OK=true
  if PORT_REPORT=$(instance_check assign-ports ${CURRENT_PORT_ARGS[@]+"${CURRENT_PORT_ARGS[@]}"}); then
    while read -r kind var from to; do
      case "$kind" in
        PORT)
          if [ "$from" != "$to" ]; then
            print_warning "Port $from taken → ${var}=${to}"
            PORT_CHANGES=$((PORT_CHANGES + 1))
          fi
          ;;
        ERROR)
          print_error "Could not find a free port near $from for $var — set $var manually in .env"
          PORT_ERRORS+=("$var (default $from)")
          ;;
        NOTE) print_warning "$var $from $to" ;;
      esac
    done <<< "$PORT_REPORT"
  else
    PORT_CHECK_OK=false
    print_error "Port check failed — ports left as in .env.example; run ./setup.sh --check afterwards"
    PORT_ERRORS+=("all ports (port check failed)")
  fi
  # Used to build DATABASE_URL below.
  PG_PORT=$(env_value POSTGRES_PORT)
  PG_PORT="${PG_PORT:-5432}"

  if [ "$PORT_CHECK_OK" = false ]; then
    :
  elif [ "$PORT_CHANGES" -gt 0 ]; then
    print_success "Reassigned $PORT_CHANGES port(s) to avoid conflicts"
  elif [ ${#CURRENT_PORT_ARGS[@]} -gt 0 ]; then
    print_success "Kept the ports from the previous .env"
  else
    print_success "All default ports are free"
  fi

  # ── Required secrets ──────────────────────────────────
  echo ""
  echo -e "  ${BOLD}Required secrets${NC}"
  echo "  These are needed to run the project. Press Enter to auto-generate where possible."
  echo ""

  # Passwords: on a re-run, keep the current ones — the database volume was
  # initialised with them, and a new one would lock api/worker out.
  ask_value POSTGRES_PASSWORD "$(generate_password)" "Enter to auto-generate"
  PG_PASS="$ANSWER"
  ask_value REDIS_PASSWORD "$(generate_password)" "Enter to auto-generate"

  # Gemini API key
  echo ""
  echo -e "  ${YELLOW}Get your Gemini API key at: https://aistudio.google.com/apikey${NC}"
  while true; do
    ask_value GEMINI_API_KEY "" "" secret
    if [ -n "$ANSWER" ]; then
      break
    fi
    print_error "Gemini API key is required"
  done

  echo ""
  echo "  Chat model. The default is Google's cheapest tier; change it any time in"
  echo "  .env, or live via PATCH /admin/settings (no restart needed)."
  ask_value GEMINI_MODEL "gemini-3.1-flash-lite" "Enter for 'gemini-3.1-flash-lite'"

  # Optional: DeepSeek as the primary model (Gemini becomes the fallback).
  # Deliberately NOT in REQUIRED_KEYS — without it the agent runs on Gemini alone.
  echo ""
  echo "  Optional: DeepSeek as the primary chat model, with Gemini as the automatic fallback."
  echo "  Note: chat content is sent to DeepSeek's servers (China) when this is set."
  read -rp "  Set up DeepSeek as the primary model? (y/N): " SETUP_DEEPSEEK
  if [[ "$SETUP_DEEPSEEK" =~ ^[Yy]$ ]]; then
    echo -e "  ${YELLOW}Get your key at: https://platform.deepseek.com/api_keys${NC}"
    read -rsp "  DEEPSEEK_API_KEY: " DEEPSEEK_KEY
    echo
    DEEPSEEK_KEY=$(sanitize "$DEEPSEEK_KEY")
    if [ -n "$DEEPSEEK_KEY" ]; then
      sed -i "s|^DEEPSEEK_API_KEY=.*|DEEPSEEK_API_KEY=$(escape_sed "$DEEPSEEK_KEY")|" "$ENV_FILE"
      print_success "DeepSeek configured (Gemini is the fallback)"
    else
      print_warning "DEEPSEEK_API_KEY left empty — agent will run on Gemini only"
    fi
  else
    print_warning "Skipped DeepSeek — agent will run on Gemini only"
  fi

  # Inter-service auth keys
  echo ""
  echo "  Inter-service authentication keys (used internally between services)."
  ask_value AI_API_KEY "$(generate_hex_key)" "Enter to auto-generate"
  ask_value WHATSAPP_API_KEY "$(generate_hex_key)" "Enter to auto-generate"

  # Construct DATABASE_URL — read defaults from .env.example so customizing
  # POSTGRES_USER/POSTGRES_DB there stays in sync.
  PG_USER=$(grep -E '^POSTGRES_USER=' "$ENV_EXAMPLE" | cut -d= -f2-)
  PG_DB=$(grep -E '^POSTGRES_DB=' "$ENV_EXAMPLE" | cut -d= -f2-)
  PG_USER="${PG_USER:-aiagent}"
  PG_DB="${PG_DB:-aiagent}"
  # Use the chosen host port (PG_PORT) so local (non-Docker) dev connects to the
  # published postgres. In Docker, the api/worker override DATABASE_URL to
  # postgres:5432 internally, so this only affects host-side connections.
  DATABASE_URL="postgresql://${PG_USER}:${PG_PASS}@localhost:${PG_PORT}/${PG_DB}"

  # The secrets above were written by ask_value; `set` quotes a value with `$`
  # or ` #` so Compose reads it back verbatim.
  instance_check --env "$ENV_FILE" set DATABASE_URL "$DATABASE_URL"

  print_success "Required secrets configured"
  if [ -n "$PREVIOUS_ENV" ]; then
    echo ""
    echo "  Values from the previous .env were kept: answering 'n' below leaves them as they are."
  fi

  # ── Optional: Cloud API ───────────────────────────────
  echo ""
  read -rp "  Set up WhatsApp Cloud API (Meta)? (y/N): " SETUP_CLOUD
  if [[ "$SETUP_CLOUD" =~ ^[Yy]$ ]]; then
    echo ""
    echo -e "  ${YELLOW}Get these from the Meta Developer Console: https://developers.facebook.com${NC}"
    read -rp "  META_PHONE_NUMBER_ID: " META_PHONE
    META_PHONE=$(sanitize "$META_PHONE")
    read -rsp "  META_ACCESS_TOKEN: " META_TOKEN
    echo
    META_TOKEN=$(sanitize "$META_TOKEN")
    read -rsp "  META_APP_SECRET: " META_SECRET
    echo
    META_SECRET=$(sanitize "$META_SECRET")
    DEFAULT_META_WEBHOOK=$(generate_hex_key)
    read -rp "  META_WEBHOOK_VERIFY_TOKEN (Enter to auto-generate; paste this into the Meta dashboard): " META_WEBHOOK
    META_WEBHOOK=$(sanitize "${META_WEBHOOK:-$DEFAULT_META_WEBHOOK}")

    META_WRITTEN=0
    write_if_set() {
      local key="$1" value="$2"
      if [ -n "$value" ]; then
        sed -i "s|^${key}=.*|${key}=$(escape_sed "$value")|" "$ENV_FILE"
        META_WRITTEN=$((META_WRITTEN + 1))
      else
        print_warning "$key left empty — Cloud API will not be fully functional"
      fi
    }
    write_if_set META_PHONE_NUMBER_ID     "$META_PHONE"
    write_if_set META_ACCESS_TOKEN        "$META_TOKEN"
    write_if_set META_APP_SECRET          "$META_SECRET"
    write_if_set META_WEBHOOK_VERIFY_TOKEN "$META_WEBHOOK"

    if [ "$META_WRITTEN" -eq 4 ]; then
      print_success "Cloud API configured"
    else
      print_warning "Cloud API partially configured ($META_WRITTEN/4 fields set)"
    fi
  else
    print_warning "Skipped Cloud API — you can set META_* vars in .env later"
  fi

  # ── Optional: Telegram ────────────────────────────────
  echo ""
  read -rp "  Set up Telegram Bot? (y/N): " SETUP_TG
  if [[ "$SETUP_TG" =~ ^[Yy]$ ]]; then
    echo ""
    echo -e "  ${YELLOW}Create a bot with @BotFather on Telegram; it will give you a token like 123:ABC.${NC}"
    read -rsp "  TELEGRAM_BOT_TOKEN: " TG_TOKEN
    echo
    TG_TOKEN=$(sanitize "$TG_TOKEN")
    DEFAULT_TG_SECRET=$(generate_hex_key)
    echo -e "  ${YELLOW}Delivery mode: 'polling' needs no public URL (good for local/dev or a host${NC}"
    echo -e "  ${YELLOW}behind NAT); 'webhook' needs a public HTTPS URL pointing at /webhook.${NC}"
    read -rp "  TELEGRAM_MODE [webhook/polling] (Enter for webhook): " TG_MODE
    TG_MODE=$(sanitize "${TG_MODE:-webhook}")
    if [ "$TG_MODE" != "polling" ]; then
      TG_MODE=webhook
    fi
    TG_SECRET="$DEFAULT_TG_SECRET"
    TG_URL=""
    if [ "$TG_MODE" = "webhook" ]; then
      read -rp "  TELEGRAM_WEBHOOK_SECRET (Enter to auto-generate): " TG_SECRET
      TG_SECRET=$(sanitize "${TG_SECRET:-$DEFAULT_TG_SECRET}")
      read -rp "  TELEGRAM_PUBLIC_WEBHOOK_URL (public https URL ending in /webhook, leave empty to skip setWebhook): " TG_URL
      TG_URL=$(sanitize "$TG_URL")
    fi

    if [ -n "$TG_TOKEN" ]; then
      sed -i "s|^TELEGRAM_BOT_TOKEN=.*|TELEGRAM_BOT_TOKEN=$(escape_sed "$TG_TOKEN")|" "$ENV_FILE"
      sed -i "s|^TELEGRAM_MODE=.*|TELEGRAM_MODE=$(escape_sed "$TG_MODE")|" "$ENV_FILE"
      sed -i "s|^TELEGRAM_WEBHOOK_SECRET=.*|TELEGRAM_WEBHOOK_SECRET=$(escape_sed "$TG_SECRET")|" "$ENV_FILE"
      if [ -n "$TG_URL" ]; then
        sed -i "s|^TELEGRAM_PUBLIC_WEBHOOK_URL=.*|TELEGRAM_PUBLIC_WEBHOOK_URL=$(escape_sed "$TG_URL")|" "$ENV_FILE"
      fi
      print_success "Telegram configured"
      print_warning "Start the container with: docker compose --profile telegram up -d"
      print_warning "In @BotFather: /setprivacy → Disable, so the bot can see group messages"
    else
      print_warning "TELEGRAM_BOT_TOKEN left empty — Telegram client will not start"
    fi
  else
    print_warning "Skipped Telegram — set TELEGRAM_* vars in .env when ready"
  fi

  # ── Optional: LlamaParse ──────────────────────────────
  LLAMA_CONFIGURED=0
  USE_DOCLING=0
  echo ""
  read -rp "  Set up LlamaParse for PDF parsing (primary parser)? (y/N): " SETUP_LLAMA
  if [[ "$SETUP_LLAMA" =~ ^[Yy]$ ]]; then
    echo -e "  ${YELLOW}Get your key at: https://cloud.llamaindex.ai (free tier: 1000 pages/day)${NC}"
    read -rsp "  LLAMA_CLOUD_API_KEY: " LLAMA_KEY
    echo
    LLAMA_KEY=$(sanitize "$LLAMA_KEY")
    if [ -n "$LLAMA_KEY" ]; then
      sed -i "s|^LLAMA_CLOUD_API_KEY=.*|LLAMA_CLOUD_API_KEY=$(escape_sed "$LLAMA_KEY")|" "$ENV_FILE"
      print_success "LlamaParse configured"
      LLAMA_CONFIGURED=1
    else
      print_warning "LLAMA_CLOUD_API_KEY left empty"
    fi
  else
    print_warning "Skipped LlamaParse"
  fi

  # ── Optional: Docling (local PDF parser) ──────────────
  echo ""
  if [ "$LLAMA_CONFIGURED" -eq 1 ]; then
    echo "  Docling is a local PDF parser — slower than LlamaParse but no API key, no network."
    echo "  With both configured, PDF_PARSER=auto falls back to Docling on LlamaParse errors."
    read -rp "  Also set up Docling as a local fallback? (y/N): " SETUP_DOCLING
  else
    echo "  No LlamaParse key set. Docling is a local PDF parser (no API key, no network)."
    echo "  Trade-offs: ~1 GB larger Docker image, slower first build, CPU-heavy parsing."
    read -rp "  Set up Docling as your PDF parser? (y/N): " SETUP_DOCLING
  fi
  if [[ "$SETUP_DOCLING" =~ ^[Yy]$ ]]; then
    USE_DOCLING=1
    sed -i "s|^INSTALL_DOCLING=.*|INSTALL_DOCLING=true|" "$ENV_FILE"
    if [ "$LLAMA_CONFIGURED" -eq 0 ]; then
      sed -i "s|^PDF_PARSER=.*|PDF_PARSER=docling|" "$ENV_FILE"
      print_success "Docling enabled as sole PDF parser (PDF_PARSER=docling)"
    else
      print_success "Docling enabled as auto-fallback (PDF_PARSER=auto)"
    fi
    echo ""
    echo -e "  ${YELLOW}Docling needs system packages for local (non-Docker) dev:${NC}"
    if command -v apt-get &>/dev/null; then
      echo "    sudo apt-get install -y poppler-utils tesseract-ocr libmagic1"
    elif command -v dnf &>/dev/null; then
      echo "    sudo dnf install -y poppler-utils tesseract file-libs"
    elif command -v pacman &>/dev/null; then
      echo "    sudo pacman -S --needed poppler tesseract file"
    elif command -v brew &>/dev/null; then
      echo "    brew install poppler tesseract libmagic"
    else
      echo "    Install poppler-utils, tesseract-ocr, and libmagic via your package manager."
    fi
    print_warning "Docker builds install these automatically; only needed for 'pnpm dev:server'."
  else
    if [ "$LLAMA_CONFIGURED" -eq 0 ]; then
      print_warning "No PDF parser configured — PDF uploads will fail until LLAMA_CLOUD_API_KEY is set or Docling is enabled"
    else
      print_warning "Skipped Docling — install later with: (cd packages/ai-api && uv sync --extra docling)"
    fi
  fi

  # ── Optional: Groq ────────────────────────────────────
  echo ""
  read -rp "  Set up Groq API for speech-to-text? (y/N): " SETUP_GROQ
  GROQ_CONFIGURED=0
  if [[ "$SETUP_GROQ" =~ ^[Yy]$ ]]; then
    echo -e "  ${YELLOW}Get your key at: https://console.groq.com/keys${NC}"
    read -rsp "  GROQ_API_KEY: " GROQ_KEY
    echo
    GROQ_KEY=$(sanitize "$GROQ_KEY")
    if [ -n "$GROQ_KEY" ]; then
      sed -i "s|^GROQ_API_KEY=.*|GROQ_API_KEY=$(escape_sed "$GROQ_KEY")|" "$ENV_FILE"
      print_success "Groq API configured"
      GROQ_CONFIGURED=1
    else
      print_warning "GROQ_API_KEY left empty"
    fi
  else
    print_warning "Skipped Groq"
  fi

  # ── Optional: Self-hosted Whisper ─────────────────────
  echo ""
  echo "  Self-hosted Whisper runs in an opt-in Docker container (profile: whisper)."
  echo "  Not enabling it here means zero extra images/RAM — you can turn it on later."
  read -rp "  Enable self-hosted Whisper for speech-to-text? (y/N): " SETUP_WHISPER
  if [[ "$SETUP_WHISPER" =~ ^[Yy]$ ]]; then
    # Uncomment the in-cluster default. Host-side dev can switch to http://127.0.0.1:8771.
    sed -i "s|^# WHISPER_BASE_URL=.*|WHISPER_BASE_URL=http://whisper:8000|" "$ENV_FILE"
    print_success "Self-hosted Whisper enabled (WHISPER_BASE_URL=http://whisper:8000)"
    print_warning "Start the container with: docker compose --profile whisper up -d"
    echo "  First startup blocks ~1–2 min while the whisper-init sidecar pulls the model."
    if [ "$GROQ_CONFIGURED" -eq 0 ]; then
      echo "  With only self-hosted Whisper configured, STT_PROVIDER=auto will use it."
    else
      echo "  With both providers set, STT_PROVIDER=auto prefers Groq and falls back to self-hosted."
    fi
  else
    if [ "$GROQ_CONFIGURED" -eq 0 ]; then
      print_warning "No STT provider configured — audio transcription will return 503 until you set GROQ_API_KEY or start the whisper profile"
    else
      print_warning "Skipped self-hosted Whisper — enable later by uncommenting WHISPER_BASE_URL in .env"
    fi
  fi

  # ── Optional: Logfire (LLM cost tracking) ─────────────
  echo ""
  echo "  Logfire tracks how many tokens each conversation uses and what it costs."
  echo "  Free tier: 10M records/month, hard-capped at \$0 — it can never bill you."
  echo "  Message content is NOT sent: token counts, cost and latency only."
  read -rp "  Set up Logfire for LLM cost tracking? (y/N): " SETUP_LOGFIRE
  if [[ "$SETUP_LOGFIRE" =~ ^[Yy]$ ]]; then
    echo -e "  ${YELLOW}Create a project and write token at: https://logfire.pydantic.dev${NC}"
    read -rsp "  LOGFIRE_TOKEN: " LOGFIRE_KEY
    echo
    LOGFIRE_KEY=$(sanitize "$LOGFIRE_KEY")
    if [ -n "$LOGFIRE_KEY" ]; then
      sed -i "s|^LOGFIRE_TOKEN=.*|LOGFIRE_TOKEN=$(escape_sed "$LOGFIRE_KEY")|" "$ENV_FILE"
      read -rp "  LOGFIRE_ENVIRONMENT (Enter for 'development'): " LOGFIRE_ENV
      LOGFIRE_ENV=$(sanitize "${LOGFIRE_ENV:-development}")
      sed -i "s|^LOGFIRE_ENVIRONMENT=.*|LOGFIRE_ENVIRONMENT=$(escape_sed "$LOGFIRE_ENV")|" "$ENV_FILE"
      print_success "Logfire configured (environment: $LOGFIRE_ENV)"
      echo "  Traces appear under the 'ai-api-worker' service — that's the process running the agent."
    else
      print_warning "LOGFIRE_TOKEN left empty — cost tracking stays disabled"
    fi
  else
    print_warning "Skipped Logfire — set LOGFIRE_TOKEN in .env later to enable cost tracking"
  fi
fi

# ── 3. Install dependencies ─────────────────────────────
print_header "Installing dependencies"

echo "  Running pnpm install:all (Node + Python)..."
if ! pnpm install:all; then
  echo ""
  print_error "pnpm install:all failed."
  if [ "$SKIP_ENV" = false ]; then
    echo "  Your .env has been saved. To retry dependencies without reconfiguring:"
  else
    echo "  To retry dependency installation:"
  fi
  echo "    pnpm install:all"
  echo "  If the issue persists, inspect the output above and report it."
  exit 1
fi

print_success "All dependencies installed"

if [ "${USE_DOCLING:-0}" -eq 1 ]; then
  echo ""
  echo "  Installing Docling Python extra (this can take a minute)..."
  if ! (cd packages/ai-api && uv sync --extra docling); then
    echo ""
    print_error "Failed to install the [docling] extra."
    print_error "Retry manually: (cd packages/ai-api && uv sync --extra docling)"
    exit 1
  fi
  print_success "Docling Python extra installed"
fi

# ── 4. Next steps ───────────────────────────────────────
print_header "Setup complete!"

if [ "${#PORT_ERRORS[@]}" -gt 0 ]; then
  echo ""
  print_warning "Could not auto-assign a free port for: ${PORT_ERRORS[*]}"
  print_warning "Set these manually in .env before starting the stack."
fi

echo ""
echo -e "  ${BOLD}Option A: Docker (recommended for production)${NC}"
echo "    docker compose up -d                               # core stack"
echo "    docker compose --profile dev up -d                 # + Adminer (DB GUI)"
echo "    docker compose --profile cloud up -d               # + WhatsApp Cloud API"
echo "    docker compose --profile telegram up -d            # + Telegram client"
echo "    docker compose --profile whisper up -d             # + self-hosted Whisper (STT)"
echo "    docker compose --profile dev --profile cloud up -d # everything"

if [ "${USE_DOCLING:-0}" -eq 1 ]; then
  echo ""
  echo -e "    ${YELLOW}Note: INSTALL_DOCLING=true is set in .env.${NC}"
  echo "    Docker builds will include Docling + OCR system deps (~1 GB larger image, slower first build)."
fi
echo ""
echo -e "  ${BOLD}Option B: Local development${NC}"
echo "    1. Start infrastructure:  docker compose up -d postgres redis"
echo "    2. Start AI API:          pnpm dev:server"
echo "    3. Start WhatsApp client: pnpm dev:whatsapp"
echo "    4. Start worker:          pnpm dev:queue"
echo ""
echo -e "  ${BOLD}Useful commands${NC}"
echo "    pnpm test          Run all tests"
echo "    pnpm lint          Check code style"
echo "    pnpm format        Format code"
echo ""
# Read host ports back from .env (fall back to defaults) so the links below
# reflect any conflict-driven reassignment.
env_port() {
  local val
  val=$(env_value "$1")
  printf '%s' "${val:-$2}"
}
DOC_API_PORT=$(env_port AI_API_PORT 8000)
DOC_WA_PORT=$(env_port WHATSAPP_API_PORT 3001)
DOC_CLOUD_PORT=$(env_port WHATSAPP_CLOUD_PORT 3002)
DOC_TG_PORT=$(env_port TELEGRAM_PORT 3003)
DOC_ADMINER_PORT=$(env_port ADMINER_PORT 8080)

echo -e "  ${BOLD}Documentation${NC}"
if [ "$(env_value API_DOCS_ENABLED)" = "true" ]; then
  echo "    AI API:     http://localhost:${DOC_API_PORT}/docs"
  echo "    WhatsApp:   http://localhost:${DOC_WA_PORT}/docs"
  echo "    Cloud API:  http://localhost:${DOC_CLOUD_PORT}/docs"
  echo "    Telegram:   http://localhost:${DOC_TG_PORT}/docs (requires --profile telegram)"
else
  echo "    API docs are off (they need no key): set API_DOCS_ENABLED=true in .env to serve /docs"
fi
echo "    DB Admin:   http://localhost:${DOC_ADMINER_PORT} (requires --profile dev)"
echo ""
