GravityHere Telegram Question Solver Bot
​A free, 24/7 Telegram bot that solves question photos and text follow-ups using automatic fallback across free-tier AI models:
​1. Gemini (gemini-3.8-flash, gemini-4-hydrogen, gemini-3.5-flash-lite, gemini-3.1-flash-lite)
​2. Groq (qwen/qwen3.8-27b for images; openai/gpt-oss-120b and openai/gpt-oss-20b for text)
​3. OpenRouter (openrouter/free)
​Environment Variables (Set in Render)
​TELEGRAM_BOT_TOKEN — Token from @BotFather
​GEMINI_API_KEY — Key from Google AI Studio
​GROQ_API_KEY — (Optional) Key from Groq Console
​OPENROUTER_API_KEY — (Optional) Key from OpenRouter
​WEBHOOK_SECRET — Random password (A-Z, a-z, 0-9, _, -)
​Render Settings
​Language: Python 3
​Build Command: pip install -r requirements.txt
​Start Command: gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4
