# Cloud AI services: set-up, privacy and limits

NOVA can answer with three cloud AI services, each through its **free** access:

| id | Service | Free key | Default model (changeable) |
|---|---|---|---|
| `groq` | Groq | <https://console.groq.com/keys> | `llama-3.3-70b-versatile` |
| `gemini` | Google Gemini | <https://aistudio.google.com/apikey> | `gemini-flash-latest` |
| `openrouter` | OpenRouter | <https://openrouter.ai/keys> | `meta-llama/llama-3.3-70b-instruct:free` |

None is required. With no service set up (the default) NOVA contacts no AI service at
all and still answers its built-in commands (`/help`, `/status`, `/time`, `/providers`,
`/settings`) on this PC.

**Free is not unlimited.** Every free tier has limits per minute and per day, and the
services change their limits and models without notice. NOVA never buys credits,
never upgrades an account and never sends a message to a paid model. When a service
says "too many requests" or "allowance used up", NOVA pauses it and tries the next one
in your list; when none can answer, it tells you why instead of inventing an answer.

## Set up a service in the window

1. Create a free key on the service's page above (no credit card is needed; do not add
   a payment method, which can turn the account into a paid one).
2. Open NOVA (`uv run nova --gui`), go to **Settings** (Ctrl+4) > **AI services**.
3. In the service's row, paste the key into the key field and press **Save key**. The
   field hides what you type and is emptied at once; the key goes only to Windows
   Credential Manager and is never shown again.
4. Switch the service **on**. With several services on, **Move up** / **Move down** set
   the order NOVA asks them in (it falls back to the next one when one cannot answer).
5. Optional: **Check key** sends one small request to see whether the key works, and
   shows the answer under the row. Nothing is sent unless you press it.
6. Ask something on the **Chat** page. Each reply is labelled with the service that
   wrote it, or with "NOVA (not AI)" when NOVA itself answers.

The list and the models chosen here are saved in NOVA's database (never the keys) and
take precedence over `[ai]` in `config.toml`; **Reset to config** forgets them. Changes
apply at once; a reply already being written finishes with the service it started with.

## Or from a console (Windows PowerShell, in the project folder)

1. Save the key in Windows Credential Manager. You type the key; it is not shown:

   ```powershell
   uv run nova --set-key groq
   ```

2. List the service in `%LOCALAPPDATA%\NOVA\config.toml` (create the file if needed),
   unless you switched it on in the window. The order is the order NOVA asks them in:

   ```toml
   [ai]
   providers = ["groq", "gemini"]
   ```

3. Check that the key works (this sends one request to the service):

   ```powershell
   uv run nova --test-provider groq
   ```

4. Ask something. The reply is labelled with the service that wrote it, or with
   `[NOVA, not AI]` when NOVA itself answers:

   ```powershell
   uv run nova --ask "Explain what a VPN does in two sentences."
   ```

`uv run nova --diagnose` lists every service, its state and its privacy note.

To remove a key: **Remove key** in the window, or `uv run nova --remove-key groq`. You can also see or delete it in
Control Panel > Credential Manager > Windows Credentials, under `NOVA 2.0/ai/<id>`.

## What is sent, and when

- **Nothing**, until a service is switched on **and** its key is saved. NOVA does not
  look up the services' addresses before that.
- With `[privacy] local_only = true`, nothing is sent to any cloud service even when
  one is switched on, and **Check key** is refused.
- When you send a chat message: the message and the earlier completely answered turns
  of the same conversation (at most 20 messages, about 24,000 characters), to the first
  service in your list that can answer. Built-in commands (`/help`, ...) are never sent.
- When you press **Check key**: one small request to that service.
- A message that contains a key or something shaped like one is not sent at all.

Conversations are saved on this PC only (see the README's Chat section).

## Where your key is, and where it is never

- Only in **Windows Credential Manager**, protected by your Windows account.
- Never in `config.toml` (a key there is ignored with a warning), the database, the logs,
  error messages or `--diagnose`. NOVA reads it at the moment of each request and sends
  it only to that service, over HTTPS, in the `Authorization` header. Redirects are not
  followed, so the key cannot be passed on to another address.

## What each service does with your messages

Read each service's own terms before you use it; in short:

- **Groq**: messages are sent to Groq in the USA.
- **Google Gemini**: on the free tier Google may use your messages to improve its
  products, and people may review them. **Do not send private data to the free Gemini
  tier.** A key from a Google Cloud project with billing turned on is charged: use a
  project without billing.
- **OpenRouter**: messages go to OpenRouter and on to the company that hosts the chosen
  free model, which may keep or use them. NOVA refuses any OpenRouter model whose id
  does not end in `:free`.

To keep everything on this PC, set `local_only = true` under `[privacy]`: NOVA then never
contacts a cloud AI service, even with keys saved.

## Optional settings

```toml
[ai]
providers = ["groq", "openrouter"]
connect_timeout_s = 10.0   # how long to wait for a connection
read_timeout_s = 60.0      # longest silence while a reply streams

[ai.provider.groq]
model = "llama-3.1-8b-instant"   # another model from the service's list
daily_requests = 500             # NOVA stops using it after this many requests a day

[ai.provider.openrouter]
daily_requests = 50              # the default: OpenRouter's documented free allowance
```

`daily_requests` is counted on this PC (in NOVA's database: counts only, never your
messages) and resets at the service's midnight (UTC for these three).

## Troubleshooting

| You see | What it means and what to do |
|---|---|
| `No API key is saved for Groq` | Save one in Settings > AI services, or run `uv run nova --set-key groq`. |
| `Groq refused the API key (HTTP 401)` | The key is wrong or was revoked: create a new one and save it again. |
| `... asks for payment (HTTP 402)` | The account has no free allowance left or needs credits. NOVA does not pay; it pauses this service. |
| `... does not offer the model ...` | The model was renamed or retired. Pick another one from the service's model list and set `model` under `[ai.provider.<id>]`. |
| `... is rate limiting requests (HTTP 429)` | Too many requests right now; NOVA waits as long as the service asks and uses the next service meanwhile. |
| `free allowance for today is used up` | Wait for the daily reset or switch on another service. |
| `Could not connect to ...` | No internet, a firewall, or a proxy. NOVA uses the system's `HTTPS_PROXY` setting if one is set. |
| `The reply ... ended early` / `was cut off` | The connection broke mid-reply; the part received is kept. Press **Retry** to ask again. |
| `No AI service is set up` in the chat | Nothing is switched on: NOVA answers built-in commands only. Set one up above. |
| `Local only is on` | `[privacy] local_only = true` in `config.toml`: NOVA sends nothing to cloud services. |
| `Cannot save the key: ...` | Windows Credential Manager is not available; NOVA never stores keys anywhere else. |
| `unknown AI provider 'x'` in `--diagnose` | A typo in `[ai] providers`; the known ids are `groq`, `gemini` and `openrouter`. |

## For developers: live tests

The automated tests never contact these services (they use an in-process mock). To try
the real services on your own PC, after saving keys:

```powershell
$env:LIVE_AI_TESTS = "1"; uv run pytest tests/live -m live -v; Remove-Item Env:LIVE_AI_TESTS
```

Each service with a saved key gets at most two small requests; one without a key is
skipped. The keys are only read, never written or deleted. CI never runs these tests.
