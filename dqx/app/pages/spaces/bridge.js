// Installed before the reviewed application runs. Its single transferred port
// is the only host capability. Instance selection stays in the parent.
(() => {
  let serial = 0;
  let version = null;
  const pending = new Map();
  const ready = new Promise((resolve) => {
    function connect(event) {
      if (
        window.parent === window || event.source !== window.parent ||
        event.origin !== location.origin || event.data?.type !== "dqx.space.connect" ||
        event.ports.length !== 1
      ) return;
      window.removeEventListener("message", connect);
      const port = event.ports[0];
      port.onmessage = ({ data }) => {
        const job = pending.get(data?.id);
        if (!job) return;
        pending.delete(data.id);
        if (!data.ok || !Number.isSafeInteger(data.version)) {
          job.reject(new Error("记录未保存。"));
          return;
        }
        version = data.version;
        job.resolve({ value: data.value, revision: version });
      };
      resolve(port);
    }
    window.addEventListener("message", connect);
  });
  function request(op, value) {
    const id = ++serial;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error("请从 DQX 重新打开。"));
      }, 15000);
      pending.set(id, {
        resolve: (data) => { clearTimeout(timer); resolve(data); },
        reject: (error) => { clearTimeout(timer); reject(error); },
      });
      ready.then((port) => {
        if (!pending.has(id)) return;
        if (op === "read") port.postMessage({ id, op });
        else port.postMessage({ id, op, version, value });
      });
    });
  }
  Object.defineProperty(window, "goBotSpace", {
    value: Object.freeze({
      data: Object.freeze({ read: () => request("read"), write: (value) => request("write", value) }),
      newId: () => crypto.randomUUID(),
    }),
  });
})();
