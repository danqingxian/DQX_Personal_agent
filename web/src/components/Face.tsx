import { DQX, memberOf } from "../crew";
import { Icon } from "./Icon";

/** A bot's portrait. The main bot is DQX; one without a portrait gets a plain figure. Always next to its name, so it stays silent. */
export function Face({ bot, size = 40 }: { bot: string | null; size?: number }) {
  const face = bot === null ? DQX.face : memberOf(bot).face;
  // Every portrait is round (docs/BRAND.md §3.3).
  const style = { width: size, height: size, borderRadius: "50%" };
  if (face) return <img className="face" src={face} alt="" style={style} />;
  return (
    <span className="face face-plain" style={style} aria-hidden="true">
      <Icon name="person" size={Math.round(size * 0.55)} />
    </span>
  );
}

/** The word DQX, in whatever colour the text around it has. */
export function Logo({ height = 24 }: { height?: number }) {
  return <span className="logo" role="img" aria-label="DQX" style={{ height, width: (height * 494) / 191 }} />;
}

/** A group's portrait: up to four of its members in one circle, as WeChat draws a group. */
export function GroupFace({ members, lead }: { members: string[]; lead: string }) {
  return (
    <span className="group-face" aria-hidden="true">
      {members.slice(0, 4).map((b) => (
        <Face key={b} bot={b === lead ? null : b} size={18} />
      ))}
    </span>
  );
}

/** A round icon in place of a portrait, for rows that are not a bot: 添加助手, 工程师. */
export function IconFace({ name, size = 44 }: { name: string; size?: number }) {
  return (
    <span className="face face-plain icon-face" style={{ width: size, height: size, borderRadius: "50%" }} aria-hidden="true">
      <Icon name={name} size={Math.round(size * 0.5)} />
    </span>
  );
}
