"""What a copied message would lose."""
from typing import Any


def _own_embed(msg: Any, embed: Any) -> bool:
    # A link's preview comes back with the link.
    if not msg.content:
        return True
    return msg.author.bot and embed.type == 'rich' and not (embed.url and embed.url in msg.content)


def refuse_loss(msgs: list[Any]) -> None:
    held = []
    for m in msgs:
        kinds = {'an embed': any(_own_embed(m, e) for e in m.embeds), 'a forwarded message': m.message_snapshots,
                 'a poll': m.poll, 'a sticker': m.stickers, 'components': m.components}
        if lost := [kind for kind, present in kinds.items() if present]:
            held.append(f'{m.id} ({", ".join(lost)})')
    if held:
        raise RuntimeError('nothing was moved: a copy would lose what these messages hold; '
                           f'copy them with --keep or leave them out: {"; ".join(held)}')
