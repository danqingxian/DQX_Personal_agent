import { useCallback, useEffect, useState } from "react";
import { pushState, startPush, stopPush, type PushState } from "../push";
import { qr } from "../qr";
import { onlyHere, pairLink, type Device, type Devices as Listing } from "../state/devices";
import { formatTime, safeText } from "../state/describe";
import type { Store } from "../state/store";

/** The owner's phones and other browsers: each signs in with its own code and can be cut off alone. */
export function Devices({ store }: { store: Store }) {
  const [listing, setListing] = useState<Listing | null>(null);
  const [failed, setFailed] = useState(false);
  const [code, setCode] = useState<{ code: string; expires_at: number } | null>(null);
  const load = useCallback(
    () =>
      store.call<Listing>("GET", "/devices").then(
        (next) => {
          setListing((last) => {
            // The device that used the code is on the list now, and the code is spent.
            if (last && next.devices.length > last.devices.length) setCode(null);
            return next;
          });
          setFailed(false);
        },
        () => setFailed(true),
      ),
    [store],
  );
  useEffect(() => void load(), [load]);
  useEffect(() => {
    if (!code) return;
    const timer = setInterval(() => {
      if (store.now() >= code.expires_at) setCode(null);
      else if (!document.hidden) void load();
    }, 3000);
    return () => clearInterval(timer);
  }, [code, load, store]);

  const offer = () => store.call<{ code: string; expires_at: number }>("POST", "/devices/code").then(setCode, () => setFailed(true));
  if (!listing) return <p className="sub">{failed ? "没读到。" : "…"}</p>;
  const owner = listing.current === null;
  return (
    <section>
      <p className="sub">每台设备一把自己的钥匙。手机丢了，在这里断开它就行，别的设备不受影响。</p>
      {failed && (
        <p className="card-state bad" role="alert">
          没做成。<button className="link-btn" onClick={() => void load()}>再试一次</button>
        </p>
      )}
      {listing.devices.length === 0 && <p className="sub">还没有登记过设备。</p>}
      <ul className="plain">
        {listing.devices.map((d) => (
          <Row key={d.id} device={d} allowed={owner || d.current} store={store} onChanged={load} />
        ))}
      </ul>
      {owner && !code && (
        <div className="pair-offer">
          <button className="btn btn-primary" onClick={() => void offer()}>
            添加手机或电脑
          </button>
        </div>
      )}
      {!owner && <p className="sub">要再加一台设备，到用访问令牌登录的那个浏览器里操作。</p>}
      {code && <Offer code={code.code} onClose={() => setCode(null)} />}
      <Knock store={store} listing={listing} onChanged={load} />
    </section>
  );
}

function Row({ device, allowed, store, onChanged }: { device: Device; allowed: boolean; store: Store; onChanged: () => Promise<void> }) {
  const [asking, setAsking] = useState(false);
  const [failed, setFailed] = useState(false);
  const drop = () =>
    store.call("DELETE", `/devices/${encodeURIComponent(device.id)}`).then(
      () => (device.current ? location.reload() : void onChanged()),
      () => setFailed(true),
    );
  return (
    <li className="set">
      <span className="set-main">
        <strong>
          {safeText(device.name)}
          {device.current ? "（这台）" : ""}
        </strong>
        <span className="sub">
          {failed ? "没断开，再试一次。" : `最近用过 ${formatTime(device.seen_at)}${device.push ? " · 有事会响" : ""}`}
        </span>
      </span>
      {allowed && (
        <span className="set-actions">
          {asking ? (
            <>
              <button className="btn btn-deny" onClick={() => void drop()}>
                断开
              </button>
              <button className="btn btn-soft" onClick={() => setAsking(false)}>
                留着
              </button>
            </>
          ) : (
            <button className="btn btn-soft" onClick={() => setAsking(true)}>
              断开…
            </button>
          )}
        </span>
      )}
    </li>
  );
}

function Offer({ code, onClose }: { code: string; onClose: () => void }) {
  const link = pairLink(location.origin, code);
  const [copied, setCopied] = useState(false);
  return (
    <div className="pair-offer">
      {onlyHere(location.hostname) ? (
        <p className="card-state bad">
          现在的地址（{location.host}）只有这台电脑打得开。手机要用，先照部署说明配好 HTTPS 地址，再从那个地址打开 DQX 来扫码。
        </p>
      ) : (
        <>
          <Code text={link} />
          <p className="sub">用手机相机扫一下。码只能用一次，十分钟后作废。</p>
        </>
      )}
      <div className="set-actions">
        <button className="btn btn-soft" onClick={() => void navigator.clipboard.writeText(link).then(() => setCopied(true))}>
          {copied ? "已复制" : "复制链接"}
        </button>
        <button className="btn btn-soft" onClick={onClose}>
          收起
        </button>
      </div>
    </div>
  );
}

/** Black on white in both themes: a camera needs the contrast. */
export function Code({ text }: { text: string }) {
  const rows = qr(text);
  if (!rows) return null;
  const size = rows.length + 8;
  const path = rows.flatMap((row, y) => row.flatMap((on, x) => (on ? [`M${x + 4} ${y + 4}h1v1h-1z`] : []))).join("");
  return (
    <svg className="qr" viewBox={`0 0 ${size} ${size}`} role="img" aria-label="配对二维码" shapeRendering="crispEdges">
      <rect width={size} height={size} fill="#fff" />
      <path d={path} fill="#000" />
    </svg>
  );
}

const WHY: Record<Exclude<PushState, "on" | "off">, string> = {
  blocked: "这个浏览器关掉了通知。到浏览器的网站设置里允许以后再来。",
  insecure: "手机提醒要用 HTTPS 地址打开 DQX 才行。",
  install: "iPhone 要先点「分享 → 添加到主屏幕」，再从主屏幕打开 DQX。",
  unsupported: "这个浏览器收不了提醒。",
};

/** Turns knocks on this device on and off. Only a device with its own key can be knocked on. */
function Knock({ store, listing, onChanged }: { store: Store; listing: Listing; onChanged: () => Promise<void> }) {
  const [state, setState] = useState<PushState | null>(null);
  const [note, setNote] = useState("");
  useEffect(() => void pushState().then(setState, () => setState("unsupported")), []);
  const run = async (what: () => Promise<PushState>) => {
    setNote("");
    try {
      setState(await what());
      await onChanged();
    } catch {
      setNote("没设成。检查网络后再试一次。");
    }
  };
  const key = listing.push_key;
  const on = state === "on" && listing.devices.some((d) => d.current && d.push);
  if (state === null || key === null) return null;
  return (
    <>
      <h3 className="set-next">有事叫我</h3>
      <div className="set">
        <span className="set-main">
          <strong>{on ? "这台设备会响" : "这台设备不会响"}</strong>
          <span className="sub">
            {note ||
              (state !== "on" && state !== "off"
                ? WHY[state]
                : listing.current === null
                  ? "先把这个浏览器登记成设备，才能单独叫它。"
                  : "只显示「有事要你看一下」，不带任何内容。内容打开 DQX 才看得到。")}
          </span>
        </span>
        <span className="set-actions">
          {listing.current === null ? (
            <button
              className="btn btn-soft"
              onClick={() =>
                void store.call<{ code: string }>("POST", "/devices/code").then(
                  ({ code }) => {
                    location.hash = `#pair=${code}`;
                    location.reload();
                  },
                  () => setNote("没设成。再试一次。"),
                )
              }
            >
              登记这个浏览器
            </button>
          ) : on ? (
            <>
              <button
                className="btn btn-soft"
                onClick={() => void store.call<{ sent: boolean }>("POST", "/devices/push").then((r) => setNote(r.sent ? "发出去了，看看响没响。" : "推送服务没收下。服务器可能连不上谷歌或苹果。"), () => setNote("没发成。"))}
              >
                试一下
              </button>
              <button className="btn btn-soft" onClick={() => void run(() => stopPush(store.call))}>
                关掉
              </button>
            </>
          ) : (state === "off" || state === "on") && (
            <button className="btn btn-primary" onClick={() => void run(() => startPush(store.call, key))}>
              打开
            </button>
          )}
        </span>
      </div>
    </>
  );
}
