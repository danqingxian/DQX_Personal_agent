import { Icon } from "../components/Icon";
import { useConnection, type Store } from "../state/store";
import { ConnectionBanner } from "./Chat";

/** A page other than a chat: one scrolling column, with the list button on narrow screens. */
export function Page({ store, label, wide, onMenu, children }: { store: Store; label: string; wide?: boolean; onMenu: () => void; children: React.ReactNode }) {
  return (
    <main className="page" aria-label={label}>
      <ConnectionBanner connection={useConnection(store)} />
      <button className="icon-btn menu-btn page-menu" onClick={onMenu} aria-label="打开列表">
        <Icon name="panel" size={20} />
      </button>
      <div className={`page-inner ${wide ? "wide" : ""}`}>{children}</div>
    </main>
  );
}
