import { useState } from "react";
import { Face } from "../components/Face";

/** Asks for the access token. The server keeps only its hash; this page keeps it in this browser. */
export function TokenGate({ rejected, onToken }: { rejected: boolean; onToken: (token: string) => void }) {
  const [value, setValue] = useState("");
  return (
    <div className="gate">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (value.trim()) onToken(value.trim());
        }}
      >
        <Face bot={null} size={88} />
        <h1>Hey DQX!</h1>
        <p>输入部署时生成的访问令牌。它只存在这个浏览器里。</p>
        <input
          type="password"
          autoComplete="current-password"
          aria-label="访问令牌"
          aria-invalid={rejected}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          autoFocus
        />
        {rejected && (
          <p className="bad" role="alert">
            令牌不对，或者已经换过了。
          </p>
        )}
        <button className="btn btn-primary" disabled={!value.trim()}>
          连接
        </button>
      </form>
    </div>
  );
}
