import { useEffect, useMemo, useState } from "react";
import type { Backend } from "./api/client";
import { Store } from "./state/store";
import { Shell } from "./views/Shell";
import { offered } from "./state/devices";
import { Pair } from "./views/Pair";
import { TokenGate } from "./views/TokenGate";

const KEY = "dqx.token";

/** Asks for a token if it needs one, then follows the session until the token stops working. */
export function App({ connect, needsToken, nativeToken }: { connect: (token: string) => Backend; needsToken: boolean; nativeToken?: string | null }) {
  const [token, setToken] = useState<string | null>(() => (needsToken ? nativeToken ?? localStorage.getItem(KEY) : ""));
  const [rejected, setRejected] = useState(false);
  const [code, setCode] = useState(() => (needsToken && !nativeToken ? offered(location.hash) : null));
  const store = useMemo(() => {
    if (token === null || code !== null) return null;
    return new Store(connect(token), () => {
      localStorage.removeItem(KEY);
      setRejected(true);
      setToken(null);
    });
  }, [token, code, connect]);
  useEffect(() => store?.start(), [store]);
  useEffect(() => store?.tasks.start(), [store]);
  useEffect(() => {
    if (!store) return;
    // A phone coming back online or to the foreground should not wait out the backoff.
    const wake = () => {
      if (document.visibilityState === "visible") store.wake();
    };
    window.addEventListener("online", wake);
    document.addEventListener("visibilitychange", wake);
    return () => {
      window.removeEventListener("online", wake);
      document.removeEventListener("visibilitychange", wake);
    };
  }, [store]);

  if (code !== null) {
    // The code is spent or given up either way, so it does not stay in the address bar.
    const leave = () => {
      history.replaceState(null, "", "/");
      setCode(null);
    };
    return (
      <Pair
        code={code}
        onCancel={leave}
        onToken={(value) => {
          localStorage.setItem(KEY, value);
          setRejected(false);
          setToken(value);
          leave();
        }}
      />
    );
  }
  if (!store) {
    return (
      <TokenGate
        rejected={rejected}
        onToken={(value) => {
          localStorage.setItem(KEY, value);
          setRejected(false);
          setToken(value);
        }}
      />
    );
  }
  return <Shell store={store} />;
}
