import { useEffect, useId, useState } from "react";
import type { Bot } from "../api/types";
import { Rejected } from "../api/errors";
import { Icon } from "../components/Icon";
import { ABILITIES, CAST, FACES, ownPersona, personaOf, readPersona } from "../crew";
import type { Store } from "../state/store";

/** `kind` decides what can be named: the owner's own bots have a name and a job, the ones that come with DQX keep theirs. */
interface Draft {
  label: string;
  job: string;
  how: string;
  tools: string[];
  hosts: string;
  model: string;
  face: string | null;
}

const HOST = /^[a-z0-9-]+(\.[a-z0-9-]+)+$/;

/** Reads what the owner typed or pasted, one site per line, down to host names. */
export function readHosts(text: string): { hosts: string[]; bad: string[] } {
  const hosts = new Set<string>();
  const bad: string[] = [];
  for (const entry of text.split(/[\s,，、]+/).filter(Boolean)) {
    const host = entry.toLowerCase().replace(/^[a-z]+:\/\//, "").replace(/[/?#:].*$/, "");
    if (HOST.test(host)) hosts.add(host);
    else bad.push(entry);
  }
  return { hosts: [...hosts], bad };
}

/** Makes a bot, or changes one. */
export function BotForm({ store, bots, lead, bot, onDone, onCancel }: { store: Store; bots: Bot[]; lead: string; bot: Bot | null; onDone: (name: string) => void; onCancel: () => void }) {
  const main = bots.find((b) => b.name === lead);
  const own = bot ? readPersona(bot.persona) : null;
  const named = bot === null || own !== null;
  // Kept through a retry, so a half-finished try is completed and not repeated.
  const [name] = useState(() => bot?.name ?? store.newBotName());
  const [draft, setDraft] = useState<Draft>(() => ({
    label: own?.label ?? "",
    job: own?.job ?? "",
    how: own?.how ?? (bot ? ownPersona(bot.persona) : ""),
    tools: bot?.tools ?? ["recall", "remember", "forget"],
    hosts: bot?.hosts.join("\n") ?? "",
    model: bot?.model ?? main?.model ?? "",
    face: bot?.face ?? null,
  }));
  const [phase, setPhase] = useState<"idle" | "busy">("idle");
  const [failed, setFailed] = useState("");
  const models = useId();
  const [offered, setOffered] = useState<string[]>([]);
  useEffect(() => {
    store.models().then(setOffered, () => setOffered([]));
  }, [store]);
  const set = (change: Partial<Draft>) => setDraft({ ...draft, ...change });
  const { hosts, bad } = readHosts(draft.hosts);
  const known = new Set(bots.flatMap((b) => b.tools));
  const label = draft.label.trim();
  const taken = named && (CAST.some((m) => m.label === label) || label === "DQX" || bots.some((b) => b.name !== name && readPersona(b.persona)?.label === label));
  const problem = named && !label ? "起个名字。" : taken ? "这个名字已经有了，换一个。" : named && !draft.job.trim() ? "写一句它管什么。" : !draft.model.trim() ? "填上模型。" : !named && !draft.how.trim() ? "设定不能空着。" : bad.length > 0 ? `这不像网址：${bad[0]}` : "";

  const save = () => {
    setPhase("busy");
    setFailed("");
    const change = {
      persona: named ? personaOf({ label, job: draft.job.trim(), how: draft.how }) : draft.how.trim(),
      model: draft.model.trim(),
      tools: draft.tools,
      hosts,
      face: draft.face,
    };
    const saved = bot ? store.editBot(name, change) : store.makeBot(name, change);
    saved.then(
      () => onDone(name),
      (error: unknown) => {
        setPhase("idle");
        setFailed(error instanceof Rejected ? "服务器没收：看看名字、模型和网址写得对不对。" : "没存上，网络好了再点一次。");
      },
    );
  };

  return (
    <form
      className="bot-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (!problem) save();
      }}
    >
      {named && (
        <>
          <label className="form-field">
            <span>叫什么</span>
            <input value={draft.label} maxLength={16} placeholder="比如：论文 bot" onChange={(e) => set({ label: e.target.value.replace(/[「」@\n]/g, "") })} />
          </label>
          <label className="form-field">
            <span>管什么</span>
            <input value={draft.job} maxLength={60} placeholder="比如：找论文，读完说重点" onChange={(e) => set({ job: e.target.value })} />
          </label>
        </>
      )}
      {name !== lead && <FacePick name={name} face={draft.face} onPick={(face) => set({ face })} />}
      <label className="form-field">
        <span>{named ? "怎么办事（可不填）" : "它的设定"}</span>
        <textarea rows={named ? 3 : 5} maxLength={4000} value={draft.how} placeholder="比如：先给结论，每条带链接，找不到就直说" onChange={(e) => set({ how: e.target.value })} />
      </label>
      <fieldset className="form-field">
        <legend>能用什么</legend>
        <ul className="plain abilities">
          {ABILITIES.filter((a) => bot?.name === lead || !a.tools.includes("delegate")).map((a) => {
            const here = a.tools.filter((t) => known.has(t));
            return (
              <li key={a.label}>
                <label className="check-row">
                  <input
                    type="checkbox"
                    checked={a.tools.some((t) => draft.tools.includes(t))}
                    onChange={(e) => {
                      const rest = draft.tools.filter((t) => !a.tools.includes(t));
                      set({ tools: e.target.checked ? [...rest, ...(here.length > 0 ? here : a.tools)] : rest });
                    }}
                  />
                  <span className="set-main">
                    <strong>{a.label}</strong>
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      </fieldset>
      {(draft.tools.includes("browser_open") || draft.tools.includes("fetch_url")) && (
        <label className="form-field">
          <span>打开不用问你的网站（可不填）</span>
          <textarea rows={2} value={draft.hosts} placeholder={"一行一个，比如\njobs.example.com"} onChange={(e) => set({ hosts: e.target.value })} />
        </label>
      )}
      <label className="form-field">
        <span>用哪个模型</span>
        <input value={draft.model} list={models} maxLength={100} autoCapitalize="off" spellCheck={false} onChange={(e) => set({ model: e.target.value })} />
        <datalist id={models}>
          {[...new Set([...offered, ...bots.map((b) => b.model)])].map((m) => (
            <option key={m} value={m}>
              {modelNote(m)}
            </option>
          ))}
        </datalist>
      </label>
      {failed && (
        <p className="card-state bad" role="alert">
          {failed}
        </p>
      )}
      <div className="card-actions">
        <button className="btn btn-primary" disabled={Boolean(problem) || phase === "busy"}>
          {phase === "busy" ? "正在存…" : bot ? "存下" : "建好"}
        </button>
        <button type="button" className="btn btn-quiet" onClick={onCancel}>
          算了
        </button>
        {problem && <span className="sub form-problem">{problem}</span>}
      </div>
    </form>
  );
}

/** Its own look (a portrait for the bots that come with DQX, a plain figure otherwise), or one of the others. DQX's stays DQX's. */
function FacePick({ name, face, onPick }: { name: string; face: string | null; onPick: (face: string | null) => void }) {
  const own = CAST.some((m) => m.name === name) ? name : null;
  const keys = [null, ...Object.keys(FACES).filter((k) => k !== "dqx" && k !== own)];
  return (
    <fieldset className="form-field">
      <legend>头像</legend>
      <div className="face-pick" role="radiogroup" aria-label="头像">
        {keys.map((k) => {
          const src = k ? FACES[k] : own ? FACES[own] : null;
          return (
            <button type="button" role="radio" key={k ?? "own"} aria-checked={face === k} aria-label={k ? `${CAST.find((m) => m.name === k)?.label ?? k}的头像` : "原来的"} onClick={() => onPick(k)}>
              {src ? (
                <img className="face" src={src} alt="" />
              ) : (
                <span className="face face-plain">
                  <Icon name="person" size={24} />
                </span>
              )}
            </button>
          );
        })}
      </div>
    </fieldset>
  );
}

function modelNote(model: string): string {
  return model.startsWith("gpt-") ? "OpenAI" : model.startsWith("deepseek") ? "DeepSeek" : "";
}
