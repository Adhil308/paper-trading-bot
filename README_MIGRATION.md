# Running zbot on GitHub Actions (paper only)

Repository: `Adhil308/paper-trading-bot` (public).

## Know this first
- **No headline source is connected.** News counts as neutral, the LLM is never called and `EVENT_RISK` cannot fire until a `HeadlineProvider` is plugged into `zbot/sentiment.py`.
- **The repository and its Actions logs are public.** Only the database is encrypted. Never commit `.env` or an unencrypted database.
- **GitHub cron is best effort.** Runs can be late or skipped, and Telegram commands are read only when a run happens.
- **Rotation only recommends.** Changing a traded asset is a manual code change.

## 1. Before you start
1. Push all code to the `main` branch. `requirements.txt` must list `pandas` and `exchange-calendars`.
2. In Telegram, create a bot with @BotFather and copy the token. Send your new bot any message.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in your browser and copy `chat.id`. Do not share that URL; it contains the token. The bot must not have a webhook set.
4. Get free API keys from Twelve Data, Groq and OpenRouter.
5. Check that the two model IDs in `zbot/sentiment.py` are still offered free.
6. Make the encryption key: `openssl rand -base64 48`. Save it in a password manager. **If you lose it, the portfolio history is gone.**

## 2. Add the secrets
Repository → Settings → Secrets and variables → Actions → New repository secret:

| Name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | from BotFather |
| `TELEGRAM_CHAT_ID` | your chat id (only this chat can command the bot) |
| `TWELVEDATA_API_KEY` | Twelve Data key |
| `GROQ_API_KEY` | Groq key |
| `OPENROUTER_API_KEY` | OpenRouter key |
| `STATE_ENCRYPTION_KEY` | the random key from step 1.6 (32+ characters) |

## 3. First run
1. Actions tab → enable workflows. Check that **tests** is green.
2. Actions → **bot** → Run workflow → branch `main` → tick **init_state** → Run.
3. Every step should be green and a `state` branch should appear.
4. Send `/status` to your bot, then run the workflow again (leave `init_state` unticked). You should get a reply showing $10,000.00.

If a run says "No state", do **not** tick `init_state` unless you really want a new portfolio. If the `state` branch exists, the box is ignored.

## 4. The test trade
It is armed from the start. The first entry that passes every rule with confidence above 70 is opened as `TEST`. It uses its own ledger, is left out of strategy results, and can happen only once. You cannot force it, and it may take days or weeks.

## 5. Halt and resume
- `/halt` blocks new entries. Open positions still exit normally. It shows as `DRAWDOWN_HALT`.
- `/resume` clears a manual halt. If a real 10% drawdown halt is active, it also clears it and restarts the peak from current equity.
- Daily and weekly halts cannot be resumed; they end with the day or week (UTC).
- Emergency stop: Actions → bot → ⋯ → Disable workflow. **This also stops stop-loss checks.**

Other commands: `/status`, `/why [asset]`, `/report`.

## 6. 7-day soak checklist
Daily:
- [ ] One briefing arrived at about 22:00 Dubai, with no duplicates.
- [ ] No unexplained red runs in Actions.
- [ ] `state` branch was updated within the last 2 hours.

Once during the week:
- [ ] `/halt`, check `/status`, then `/resume`.
- [ ] Run the workflow twice within a minute: no duplicate trade or message.
- [ ] Skim a run log: no token, key or chat id visible.
- [ ] Do the checks in `ACCEPTANCE.md`.

## 7. Restore or inspect state
```bash
git fetch origin state
git show origin/state:zbot.db.gpg > zbot.db.gpg
gpg -o data/zbot.db -d zbot.db.gpg      # asks for the key
```
`zbot.db.prev.gpg` is the previous run's state. To roll back, disable the workflow, push that file to the `state` branch as `zbot.db.gpg`, then enable it again. Trades and messages after that point may repeat.

If a run sends messages but fails at **Save state**, the next run can repeat them. Fix the push error first.

## 8. Backtest and scores
```bash
export TWELVEDATA_API_KEY=...            # in your shell only
python -m zbot.backtest --download --data data/history
python scripts/refresh_scores.py
```

## 9. Oracle VM later (optional)
1. Disable the **bot** workflow first. Two hosts must never run together.
2. Clone the repo, install requirements, create `.env` (mode 600).
3. Restore the database (section 7) to `ZBOT_DB_PATH`.
4. Add one systemd service that runs `telegram_bot`, `cycle`, `forecast`, `briefing`, `rotation` in that order, with a timer every 30 minutes and `EnvironmentFile=` pointing at `.env`.
