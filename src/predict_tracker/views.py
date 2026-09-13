"""Interactive components: the menu buttons and the access-request buttons.

The approve/deny pair is a :class:`discord.ui.DynamicItem`, so its state lives
entirely in the custom_id. That matters because those buttons sit in a DM that
may be clicked days later, long after the process that sent it has been
restarted — a plain view would have gone cold by then.
"""

from __future__ import annotations

import logging

import discord

from . import panels
from .tracker import Tracker, access_for, approve_user, deny_user, is_admin

log = logging.getLogger(__name__)


def _tracker(interaction: discord.Interaction) -> Tracker:
    return interaction.client.tracker  # type: ignore[attr-defined]


class AccessDecision(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"pf:access:(?P<action>appr|deny):(?P<uid>\d+)",
):
    """Approve or deny one pending access request."""

    def __init__(self, action: str, uid: int):
        super().__init__(discord.ui.Button(
            label="✅ Approve" if action == "appr" else "🚫 Deny",
            style=discord.ButtonStyle.success if action == "appr"
            else discord.ButtonStyle.danger,
            custom_id=f"pf:access:{action}:{uid}",
        ))
        self.action = action
        self.uid = uid

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # noqa: D102
        return cls(match["action"], int(match["uid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        tracker = _tracker(interaction)
        if not is_admin(interaction.user.id, tracker):
            await interaction.response.send_message("⛔ Not authorised.",
                                                    ephemeral=True)
            return

        if self.action == "appr":
            rec = approve_user(tracker, self.uid)
            note = "✅ Approved." if rec else "Nothing to approve — already handled."
            if rec is not None:
                await send_welcome(interaction.client, self.uid,
                                   "✅ You're in. Welcome!")
        else:
            denied = deny_user(tracker, self.uid)
            note = "🚫 Denied." if denied else "Nothing to deny — already handled."
            if denied:
                await _try_dm(interaction.client, self.uid,
                              "Your access request was declined.")

        # Retire the buttons so the decision can't be second-guessed by
        # another admin clicking the stale copy in their own DM.
        await interaction.response.edit_message(content=note, view=None)


def access_request_view(uid: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(AccessDecision("appr", uid))
    view.add_item(AccessDecision("deny", uid))
    return view


async def _try_dm(client: discord.Client, uid: int, content: str = "",
                  embed: discord.Embed | None = None,
                  view: discord.ui.View | None = None) -> bool:
    """Best-effort DM; Discord may simply refuse to let us write to someone."""
    try:
        user = client.get_user(uid) or await client.fetch_user(uid)
        await user.send(content=content or None, embed=embed,
                        view=view or discord.utils.MISSING)
    except (discord.Forbidden, discord.NotFound, discord.HTTPException) as exc:
        log.warning("could not DM %s: %s", uid, exc)
        return False
    return True


async def notify_admins_new_request(client: discord.Client, tracker: Tracker,
                                    uid: int, name: str) -> None:
    for admin_id in sorted(tracker.secrets.admin_ids):
        await _try_dm(
            client, admin_id,
            content=f"🆕 **{discord.utils.escape_markdown(name)}** "
                    f"(`{uid}`) wants access.",
            view=access_request_view(uid),
        )


async def send_welcome(client: discord.Client, uid: int, headline: str) -> None:
    """Hand a newly-approved user something usable, not just a "you're in"."""
    await _try_dm(client, uid, content=headline, embed=panels.help_embed())


class MenuView(discord.ui.View):
    """The buttons under ``/menu``.

    Short-lived on purpose: the message is ephemeral and personal, and every
    action behind these buttons is also a slash command, so an expired menu
    costs the user one ``/menu`` rather than access to anything.
    """

    def __init__(self, timeout: float = 300):
        super().__init__(timeout=timeout)

    async def _redraw(self, interaction: discord.Interaction,
                      build) -> None:
        tracker = _tracker(interaction)
        access, reason = access_for(tracker, interaction.user.id)
        if access is None:
            await interaction.response.edit_message(
                content="⛔ Your access has changed — run `/status` again.",
                embed=None, view=None,
            )
            return
        await interaction.response.edit_message(
            content=None, embed=build(tracker, access, interaction.user.id),
            view=self,
        )

    @discord.ui.button(label="Status", emoji="📊",
                       style=discord.ButtonStyle.primary,
                       custom_id="pf:menu:status")
    async def status(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        await self._redraw(interaction, panels.status_embed)

    @discord.ui.button(label="Wallets", emoji="👛",
                       style=discord.ButtonStyle.secondary,
                       custom_id="pf:menu:wallets")
    async def wallets(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        await self._redraw(interaction,
                           lambda _t, access, _u: panels.wallets_embed(access))

    @discord.ui.button(label="Help", emoji="❓",
                       style=discord.ButtonStyle.secondary,
                       custom_id="pf:menu:help")
    async def help(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        await self._redraw(
            interaction,
            lambda _t, access, _u: panels.help_embed(access.is_admin),
        )
