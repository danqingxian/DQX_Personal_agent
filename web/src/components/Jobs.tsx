import { labelOf } from "../crew";
import { firstLine, type Job, type JobState } from "../state/selectors";
import { Face } from "./Face";
import { Icon } from "./Icon";
import type { Store } from "../state/store";
import { Markdown } from "./Markdown";
import { TraceLink } from "./Trace";

const STATE: Record<JobState, string> = { doing: "在办", asking: "待确认", done: "办完", failed: "没办成", stopped: "停下了" };

export function JobTag({ state }: { state: JobState }) {
  return (
    <span className={`job-tag job-${state}`}>
      {state === "done" && <Icon name="check" size={15} />}
      {STATE[state]}
    </span>
  );
}

/** One job: who has it, what it is about, where it stands. Opens to the whole task and answer, and with a store to what it took. */
export function JobRow({ job, showBot = true, store }: { job: Job; showBot?: boolean; store?: Store }) {
  const line = firstLine(job.state === "done" ? job.answer : job.task);
  return (
    <li className="job">
      <details>
        <summary>
          {showBot && <Face bot={job.bot} size={46} />}
          <span className="job-main">
            {showBot && <strong className="job-bot">{labelOf(job.bot)}</strong>}
            <span className="job-line">{line || "没有留下说明"}</span>
          </span>
          <JobTag state={job.state} />
        </summary>
        <div className="job-more">
          <p className="job-label">交代的事</p>
          <p className="job-task">{job.task || "没有留下说明"}</p>
          {job.answer && (
            <>
              <p className="job-label">交回来的</p>
              <Markdown text={job.answer} />
            </>
          )}
          {store && job.trace && job.state !== "doing" && job.state !== "asking" && <TraceLink store={store} turn={job.trace.turn} from={job.trace.from} />}
        </div>
      </details>
    </li>
  );
}

/** What DQX handed out in one reply, each bot with its own progress. */
export function Handout({ jobs }: { jobs: Job[] }) {
  return (
    <section className="handout" aria-label="分头办">
      <ul className="jobs">
        {jobs.map((job) => (
          <JobRow key={job.key} job={job} />
        ))}
      </ul>
    </section>
  );
}
