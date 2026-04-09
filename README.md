# Discord Leveling Bot with Auto-Roles

A feature-rich Discord bot that tracks user activity, awards XP, levels up members, and automatically assigns roles based on level milestones.

## Features

✨ **Leveling System**
- Earn XP by sending messages
- Anti-spam cooldown system
- Progressive leveling formula
- Level-up notifications with embeds

🎭 **Auto-Role Assignment**
- Automatically assigns roles when members reach specific levels
- Configurable level milestones
- Supports multiple role tiers

📊 **Ranking & Leaderboards**
- Check your own or others' ranks
- Server-wide leaderboard
- Beautiful Discord embeds

⚙️ **Admin Controls**
- Configure level roles
- Manually set user XP
- View all configured roles

## Installation

### Prerequisites
- Python 3.8 or higher
- A Discord account and server

### Step 1: Create a Discord Bot

1. Go to [Discord Developer Portal](https://discord.com/developers/applications)
2. Click "New Application" and give it a name
3. Go to the "Bot" section and click "Add Bot"
4. Under "Privileged Gateway Intents", enable:
   - ✅ MESSAGE CONTENT INTENT
   - ✅ SERVER MEMBERS INTENT
   - ✅ PRESENCE INTENT (optional)
5. Click "Reset Token" and copy your bot token (keep this secret!)

### Step 2: Invite the Bot to Your Server

1. In the Developer Portal, go to "OAuth2" → "URL Generator"
2. Select scopes:
   - ✅ `bot`
   - ✅ `applications.commands`
3. Select bot permissions:
   - ✅ Send Messages
   - ✅ Embed Links
   - ✅ Read Message History
   - ✅ Manage Roles
   - ✅ View Channels
4. Copy the generated URL and open it in your browser
5. Select your server and authorize the bot

### Step 3: Install the Bot

```bash
# Clone or download this repository
cd discord_bot

# Install dependencies
pip install -r requirements.txt

# Create .env file from example
cp .env.example .env

# Edit .env and add your bot token
# DISCORD_BOT_TOKEN=your_actual_token_here
```

### Step 4: Run the Bot

```bash
python bot.py
```

You should see: `YourBotName is now online!`

## Setup & Configuration

### Creating Roles for Levels

1. In your Discord server, create roles for each level milestone:
   - Example: "Level 5", "Level 10", "Level 15", etc.
2. Make sure the bot's role is **higher** than the roles it will assign
3. Use the `!setlevelrole` command to configure them

### Configuring Level Roles

```
!setlevelrole <level> <@role>
```

**Examples:**
```
!setlevelrole 5 @Beginner
!setlevelrole 10 @Regular
!setlevelrole 15 @Active
!setlevelrole 20 @Expert
!setlevelrole 25 @Legend
```

## Commands

### For Everyone

| Command | Description | Example |
|---------|-------------|---------|
| `!rank` | Check your current level and XP | `!rank` |
| `!rank @user` | Check another user's rank | `!rank @John` |
| `!leaderboard` | Show top 10 users | `!leaderboard` |
| `!leaderboard 20` | Show top 20 users | `!leaderboard 20` |
| `!showlevelroles` | View configured level roles | `!showlevelroles` |

### For Administrators

| Command | Description | Example |
|---------|-------------|---------|
| `!setlevelrole <level> <@role>` | Assign a role to a level | `!setlevelrole 10 @Regular` |
| `!removelevelrole <level>` | Remove role assignment | `!removelevelrole 10` |
| `!setxp @user <amount>` | Manually set user's XP | `!setxp @John 500` |

## How It Works

### XP & Leveling System

- **XP per message:** 15 XP (configurable in `config.json`)
- **Cooldown:** 60 seconds between XP gains (prevents spam)
- **Level formula:** XP needed = 5 × (level²) + 50 × level + 100

**Level progression example:**
- Level 1: 155 XP
- Level 5: 475 XP
- Level 10: 1,100 XP
- Level 20: 3,100 XP

### Auto-Role Assignment

When a user reaches a configured level:
1. Bot automatically detects the level-up
2. Checks if there's a role configured for that level
3. Assigns the role to the member
4. Sends a notification with the new role

### Data Storage

All data is stored in JSON files:
- `levels.json` - User XP and level data per server
- `config.json` - Bot configuration and role assignments

## Customization

Edit `config.json` to customize:

```json
{
    "xp_per_message": 15,           // XP awarded per message
    "xp_cooldown_seconds": 60,      // Cooldown between XP gains
    "level_roles": {
        "5": 123456789,             // Role ID for level 5
        "10": 987654321,            // Role ID for level 10
        ...
    }
}
```

## Troubleshooting

### Bot doesn't respond to commands
- Check that the bot is online
- Verify bot has "Read Messages" and "Send Messages" permissions
- Ensure MESSAGE CONTENT INTENT is enabled in Discord Developer Portal

### Auto-roles not working
- Verify the bot's role is **above** the roles it's trying to assign
- Check bot has "Manage Roles" permission
- Confirm roles are set with `!showlevelroles`

### XP not being awarded
- Check if user is on cooldown (60 seconds by default)
- Verify bot can read messages in that channel
- Bot ignores messages from other bots

### Role hierarchy error
Discord bots can only manage roles **below** their highest role. To fix:
1. Go to Server Settings → Roles
2. Drag the bot's role above the level roles
3. Try again

## Advanced Configuration

### Changing XP Formula

Edit the `xp_for_level()` function in `bot.py`:

```python
def xp_for_level(level):
    # Default: 5 * (level ** 2) + 50 * level + 100
    # Linear: return level * 100
    # Exponential: return int(100 * (1.5 ** level))
    return 5 * (level ** 2) + 50 * level + 100
```

### Adding More Level Tiers

Simply use `!setlevelrole` for any level:
```
!setlevelrole 50 @Master
!setlevelrole 75 @Grandmaster
!setlevelrole 100 @Legendary
```

## Security

- **Never share your bot token** - treat it like a password
- Store the token in `.env` file (not committed to git)
- Restrict admin commands to users with Administrator permission

## Support & Contributing

If you encounter issues:
1. Check the troubleshooting section
2. Verify all permissions are set correctly
3. Check the console for error messages

## License

Free to use and modify for your Discord server!

---

**Enjoy your leveling bot! 🎉**
