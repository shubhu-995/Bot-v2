# Blazenodes Discord VPS Bot

This repository contains a Discord bot that can provision Docker-based VPS instances for users and provides many administrative and hosting-related commands.

Files included:
- `bot.py` — main bot code
- `Dockerfile` — container image for the bot
- `requirements.txt` — Python dependencies
- `.env.example` — example environment variables
- `docker-compose.yml` — optional compose file

Notes:
- The bot supports Docker-based provisioning (if Docker is available where it runs).
- For production, run the bot inside a VM or server that has Docker and sufficient privileges if you want actual container provisioning.
- This project is based on the uploaded `bot.py` (original implementation). Key database schema and Dockerfile template ideas were adapted from the provided file. See citations in the chat for the source.
