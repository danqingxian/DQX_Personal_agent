import { InteractionCard, InteractionTitle } from "../components/Cards";
import { safeText } from "../state/describe";
import { waitingElsewhere } from "../state/selectors";
import { useStoreState, type Store } from "../state/store";
import { Page } from "./Page";
import type { Go } from "./Shell";
import { askedBy } from "./Today";

/** Every card that needs the owner, from any thread: a list, and the chosen one in full. */
export function Waiting({ store, id, go, onMenu }: { store: Store; id: string | undefined; go: Go; onMenu: () => void }) {
  const state = useStoreState(store, (s) => s);
  const all = waitingElsewhere(state, "");
  const chosen = all.find((e) => e.card.id === id) ?? all[0];
  const target = chosen?.card.prompt.arguments?.item;
  return (
    <Page store={store} label="待确认" wide onMenu={onMenu}>
      <div className="waiting">
        <section className="waiting-list">
          <h1>待确认</h1>
          {all.length === 0 && <p className="sub">没有事在等你。</p>}
          <ul className="plain">
            {all.map(({ card, item }) => (
              <li key={card.id}>
                <button className="pick" aria-current={card === chosen?.card ? "true" : undefined} onClick={() => go({ page: "waiting", id: card.id })}>
                  <InteractionTitle card={card} />
                  <span className="sub">{item ? safeText(item.title) : askedBy(state, card.turn)}</span>
                </button>
              </li>
            ))}
          </ul>
        </section>
        {chosen && (
          <div className="waiting-card">
            <InteractionCard
              key={chosen.card.id}
              card={chosen.card}
              command={state.commands[`respond:${chosen.card.id}`]}
              item={chosen.item}
              target={typeof target === "string" ? (state.items[target] ?? null) : null}
              onAnswer={(card, answer) => store.respond(card, answer)}
              onRevise={(card, text) => store.revise(card, text)}
              onStop={(turn) => store.stop(turn)}
            />
          </div>
        )}
      </div>
    </Page>
  );
}
