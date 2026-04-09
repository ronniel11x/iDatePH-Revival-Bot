# Quick Start Guide

## 5-Minute Setup

### 1. Get Your Bot Token (2 minutes)

1. Go to https://discord.com/developers/applications
2. Click **"New Application"** → Name it (e.g., "Level Bot")
3. Go to **"Bot"** tab → Click **"Add Bot"**
4. Enable these intents:
   - ✅ MESSAGE CONTENT INTENT
   - ✅ SERVER MEMBERS INTENT
5. Click **"Reset Token"** → Copy the token

### 2. Invite Bot to Server (1 minute)

1. Go to **"OAuth2"** → **"URL Generator"**
2. Select: `bot` and `applications.commands`
3. Select permissions: `Send Messages`, `Embed Links`, `Manage Roles`, `Read Message History`
4. Copy URL → Open in browser → Select your server

### 3. Run the Bot (2 minutes)

```bash
# Install dependencies
pip install discord.py python-dotenv

# Create .env file
echo "DISCORD_BOT_TOKEN=YOUR_TOKEN_HERE" > .env

# Run the bot
python bot.py
```

### 4. Configure Level Roles

In your Discord server:

```
!setlevelrole 5 @Beginner
!setlevelrole 10 @Regular
!setlevelrole 20 @Expert
```

**Done! 🎉** Your bot is now tracking XP and auto-assigning roles!

## Important Notes

⚠️ **Role Hierarchy**: The bot's role must be ABOVE the roles it assigns
⚠️ **Permissions**: Bot needs "Manage Roles" permission
✅ **XP Cooldown**: Users get XP once per minute to prevent spam

## Test It

1. Send some messages in your server
2. Wait 1 minute between messages (cooldown)
3. Use `!rank` to see your progress
4. Level up to see auto-role assignment!

## Common Commands

- `!rank` - See your level
- `!leaderboard` - Top users
- `!showlevelroles` - View configured roles
- `!setlevelrole <level> <@role>` - Configure role (Admin)
