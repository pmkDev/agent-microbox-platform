// Cloudflare Turnstile: every run a visitor starts carries a fresh widget token, which the
// Worker checks with Turnstile's siteverify API before it counts or starts anything (spec
// user story 70). Pure: the node tests check it with a fake fetch.

export const SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify";
const MAX_TOKEN_LENGTH = 2048;

export type Fetch = (input: Request) => Promise<Response>;

/**
 * Whether Turnstile accepts the token. False without a secret, for a missing or oversized
 * token, and whenever siteverify cannot be asked: no token, no run.
 */
export async function verifyTurnstile(
  token: unknown,
  remoteIp: string | null,
  secret: string | undefined,
  fetcher: Fetch,
): Promise<boolean> {
  if (secret === undefined || secret.length === 0) return false;
  if (typeof token !== "string" || token.length === 0 || token.length > MAX_TOKEN_LENGTH) return false;
  const form = new FormData();
  form.set("secret", secret);
  form.set("response", token);
  if (remoteIp !== null) form.set("remoteip", remoteIp);
  try {
    const answer = await fetcher(new Request(SITEVERIFY_URL, { method: "POST", body: form }));
    if (!answer.ok) return false;
    const result = (await answer.json()) as { success?: unknown };
    return result.success === true;
  } catch {
    return false;
  }
}
