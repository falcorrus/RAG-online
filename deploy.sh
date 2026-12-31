#!/bin/bash

# Default commit message if none provided
MSG="${1:-Update $(date +'%Y-%m-%d %H:%M:%S')}"

echo "🚀 Starting deployment..."

# 0. Pull storage from server first
./pull_storage.sh

echo "📝 Commit message: '$MSG'"

# 1. Add all changes
git add .

# 2. Commit
git commit -m "$MSG"

# 3. Push to VPS (vps.reloto.ru → /opt/easyFAQ.online, хук post-receive + рестарт easyfaq-online)
echo "📤 Pushing to VPS..."
git push vps master

# 4. Push to GitHub (Backup)
echo "☁️  Pushing to GitHub..."
git push origin master

echo "✅ Done! Site updated."
