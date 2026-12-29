import { useState } from "react";
import { Face } from "../components/Face";
import { Rejected } from "../api/errors";
import { claim, deviceName } from "../state/devices";

/** Opened from a code the owner showed on a browser already signed in. */
export function Pair({ code, onToken, onCancel }: { code: string; onToken: (token: string) => void; onCancel: () => void }) {
  const [name, setName] = useState(() => deviceName(navigator.userAgent));
  const [phase, setPhase] = useState<"idle" | "busy" | "closed" | "failed">("idle");
  async function go() {
    setPhase("busy");
    try {
      onToken(await claim(code, name.trim()));
    } catch (error) {
      setPhase(error instanceof Rejected ? "closed" : "failed");
    }
  }
  return (
    <div className="gate">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void go();
        }}
      >
        <Face bot={null} size={88} />
        <h1>连到 DQX</h1>
        <p>给这台设备起个名字。以后丢了或不用了，可以在设置里单独断开它。</p>
        <input aria-label="设备名" maxLength={40} value={name} onChange={(e) => setName(e.target.value)} />
        {phase === "closed" && (
          <p className="bad" role="alert">
            这个码已经用过或过期了。回到原来的设备，在「设置 → 设备」里再开一个。
          </p>
        )}
        {phase === "failed" && (
          <p className="bad" role="alert">
            没连上 DQX。检查网络后再试一次。
          </p>
        )}
        <button className="btn btn-primary" disabled={!name.trim() || phase === "busy" || phase === "closed"}>
          {phase === "busy" ? "正在连接…" : "连接"}
        </button>
        <button type="button" className="link-btn" onClick={onCancel}>
          不连了
        </button>
      </form>
    </div>
  );
}
