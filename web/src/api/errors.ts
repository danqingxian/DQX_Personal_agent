import type { ApiError } from "./types";

/** The server answered with an error body. Retrying the same request will not help. */
export class Rejected extends Error {
  constructor(
    readonly status: number,
    readonly error: ApiError,
  ) {
    super(`${status} ${error.code}: ${error.message}`);
  }
}

/** The token is wrong or gone: the page asks for a new one. */
export class Unauthorized extends Rejected {}

/** The server or a proxy failed (5xx): the same request may succeed later. */
export class Transient extends Error {}

/**
 * Whether trying again can help. Network failures surface from fetch and from
 * reading a body as TypeError; a stalled stream is aborted by its silence timer.
 * Anything else is a bug in this page or a broken frame, and retrying would
 * only loop on the same event.
 */
export function isTransient(error: unknown): boolean {
  return (
    error instanceof Transient ||
    error instanceof TypeError ||
    (error instanceof DOMException && (error.name === "AbortError" || error.name === "TimeoutError"))
  );
}

/** Turns a failed response into the matching error. */
export async function failure(response: Response): Promise<Error> {
  const error = await readError(response);
  if (response.status === 401) return new Unauthorized(401, error);
  if (response.status >= 500) return new Transient(`${response.status} ${error.code}`);
  return new Rejected(response.status, error);
}

async function readError(response: Response): Promise<ApiError> {
  try {
    const body = (await response.json()) as { error?: ApiError };
    if (body.error) return body.error;
  } catch {
    // Not JSON (a proxy's error page, say): fall through to a generic error.
  }
  return { code: `http_${response.status}`, message: response.statusText };
}
