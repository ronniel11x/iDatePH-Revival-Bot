module.exports = {
  apps: [
    {
      name: "discord-bot",
      cwd: "/home/ubuntu/discordlbot",
      script: "main.py",
      interpreter: "/usr/bin/python3",
      autorestart: true,
      max_restarts: 0,
      restart_delay: 5000,
      env: {
        BOT_ADMIN_API_ENABLED: "1",
        BOT_ADMIN_HOST: "127.0.0.1",
        BOT_ADMIN_PORT: "8081",
        BOT_ADMIN_BASE_PATH: "/admin/bot",
        BOT_ADMIN_TOKEN: "mRm0f_K2CrKEEG_jV8VkdCAIKfMhxVv9kILNX3PQ8sE",
        PYTHONUNBUFFERED: "1"
      }
    }
  ]
};
