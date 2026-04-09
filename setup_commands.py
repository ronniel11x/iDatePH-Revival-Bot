"""
setup_commands.py — All !setup* bot commands extracted from main.py.

Usage from main.py:
    import setup_commands
    setup_commands.register(bot, ...)
"""

import discord
from discord.ext import commands


def register(bot, *,
             VERIFY_BUTTON_CHANNEL_ID,
             VERIFY_BUTTON_TEXT,
             VerifyStartView,
             LF_CLAN_BUTTON_TEXT,
             LFClanRoleView,
             TICKET_SETUP_CHANNEL_ID,
             TicketCreateView,
             ensure_level_roles,
             SupportTicketView):
    """Register all setup commands on the given bot instance."""

    @bot.command(name='setupverify')
    @commands.has_permissions(administrator=True)
    async def setup_verify(ctx):
        """Post the Verify button message in the configured channel (Admin only)."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return

        verify_channel = ctx.guild.get_channel(VERIFY_BUTTON_CHANNEL_ID) or bot.get_channel(VERIFY_BUTTON_CHANNEL_ID)
        if not verify_channel:
            await ctx.send("❌ Verify button channel not found.")
            return

        embed = discord.Embed(
            title="✅ Verify",
            description=VERIFY_BUTTON_TEXT,
            color=discord.Color.green()
        )

        try:
            await verify_channel.send(embed=embed, view=VerifyStartView())
            await ctx.send(f"✅ Verify button posted in {verify_channel.mention}.")
        except discord.Forbidden:
            await ctx.send("❌ I don't have permission to send messages in the verify channel.")
        except Exception as e:
            await ctx.send(f"❌ Failed to post verify button: {e}")

    @bot.command(name='setuplfclan', aliases=['setupclanbutton'])
    @commands.has_permissions(administrator=True)
    async def setup_lf_clan(ctx):
        """Post the LF Clan button message in the configured channel (Admin only)."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return

        target_channel = ctx.guild.get_channel(VERIFY_BUTTON_CHANNEL_ID) or bot.get_channel(VERIFY_BUTTON_CHANNEL_ID)
        if not target_channel:
            await ctx.send("❌ Target channel not found.")
            return

        embed = discord.Embed(
            title="🧭 LF Clan",
            description=LF_CLAN_BUTTON_TEXT,
            color=discord.Color.blurple()
        )

        try:
            await target_channel.send(embed=embed, view=LFClanRoleView())
            await ctx.send(f"✅ LF Clan button posted in {target_channel.mention}.")
        except discord.Forbidden:
            await ctx.send("❌ I don't have permission to send messages in that channel.")
        except Exception as e:
            await ctx.send(f"❌ Failed to post LF Clan button: {e}")

    @bot.command(name='setup', aliases=['setupticket'])
    @commands.has_permissions(administrator=True)
    async def setup_ticket(ctx):
        """Post the GM Ticket panel with 3 buttons in the ticket channel (Admin only)."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return

        ticket_channel = ctx.guild.get_channel(TICKET_SETUP_CHANNEL_ID) or bot.get_channel(TICKET_SETUP_CHANNEL_ID)
        if not ticket_channel:
            await ctx.send("❌ Ticket setup channel not found.")
            return

        embed = discord.Embed(
            title="🎫 GM Ticket Support",
            description=(
                "If you need help on your ban account press the **Ban Appeal** Button.\n\n"
                "If you need GM assistance on in-game rewards, report users, etc. "
                "press the **GM Assistance** button.\n\n"
                "If you are supporting our server you can support us by clicking "
                "the **Donation** button."
            ),
            color=discord.Color.blue()
        )
        embed.set_footer(text="Click a button below to open a ticket")

        try:
            await ticket_channel.send(embed=embed, view=TicketCreateView())
            await ctx.send(f"✅ Ticket panel posted in {ticket_channel.mention}.")
        except discord.Forbidden:
            await ctx.send("❌ I don't have permission to send messages in the ticket channel.")
        except Exception as e:
            await ctx.send(f"❌ Failed to post ticket panel: {e}")

    @bot.command(name='setuproles', aliases=['autolevelroles', 'makelevelroles'])
    @commands.has_permissions(administrator=True)
    async def setup_level_roles_cmd(ctx):
        """Create/ensure roles exist for every milestone level title and map them."""
        created, reused, failed = await ensure_level_roles(ctx.guild)

        embed = discord.Embed(
            title="🎭 Level Role Setup",
            color=discord.Color.green() if not failed else discord.Color.orange(),
            description="Configured role mappings for all milestone levels."
        )
        if created:
            embed.add_field(name="Created", value="\n".join(created), inline=False)
        if reused:
            embed.add_field(name="Reused", value="\n".join(reused), inline=False)
        if failed:
            embed.add_field(name="Failed", value="\n".join(failed), inline=False)

        await ctx.send(embed=embed)

    @bot.command(name='setupsupport')
    @commands.has_permissions(administrator=True)
    async def setup_support(ctx):
        """Post the Support Ticket panel with a game support button (Admin only)."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return

        embed = discord.Embed(
            title="Support ticket Panel",
            description=(
                "**Create a ticket based on your concern so our team can assist you properly.**\n\n"
                "🛡️ **Client Support** — Client crashes, lag issues, errors, or connectivity problems\n"
                "📥 **Download Support** — Installation, patching, or download issues\n"
                "💬 **Chat with Support** — General questions or other concerns\n\n"
                "⚠️ **Tickets created for Item or Cash Requests will be ignored and automatically closed.** "
                "Do not open a ticket for no reason."
            ),
            color=discord.Color.dark_grey()
        )

        try:
            await ctx.channel.send(embed=embed, view=SupportTicketView())
            # Delete the command message to keep the channel clean
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except discord.Forbidden:
            await ctx.send("❌ I don't have permission to send messages in this channel.")
        except Exception as e:
            await ctx.send(f"❌ Failed to post support ticket panel: {e}")
