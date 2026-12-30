/* HTTP client — the only module allowed to call fetch. Each wrapper throws on
   a non-ok response, carrying the server's `detail` message across, and the
   HTTP status on the error, so a caller can tell "your session expired" (401)
   or "top up the wallet" (402) from "the model refused". */

function requestError(message, status) {
  const error = new Error(message);
  error.status = status;
  return error;
}

async function readError(response) {
  const data = await response.json().catch(() => ({}));
  const detail = Array.isArray(data.detail) ? data.detail[0]?.msg : data.detail;
  return requestError(detail || `Request failed (${response.status}).`, response.status);
}

export async function postForm(url, body) {
  const response = await fetch(url, { method: "POST", body });
  if (!response.ok) throw await readError(response);
  return response.json().catch(() => ({}));
}

async function getJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw await readError(response);
  return response.json();
}

async function deleteResource(url) {
  const response = await fetch(url, { method: "DELETE" });
  if (!response.ok && response.status !== 404) throw await readError(response);
  return response.status !== 404;
}

/* The AI Grader account's one-click sample photo. 404 for everyone else. */
export async function fetchSamplePhoto() {
  const response = await fetch("/api/grader/sample-photo", { cache: "no-store" });
  if (!response.ok) throw requestError("No sample photo is available.", response.status);
  return response.blob();
}

/* A draft's images live under /media for its 24-hour life. */
export function draftImageUrl(generationId, stem = "cartoon") {
  return `/media/${generationId}/${stem}`;
}

/* The admin review screen: one press paints one missing plate. */
export function paintMissingPlate(storyKey) {
  return postForm(`/admin/plates/${storyKey}/paint.json`, new FormData());
}

/* The studio: comics, chosen takes, and the drafts behind them. */
export function createStudioClient() {
  return {
    checkName: (name) => getJson(`/api/name-check?${new URLSearchParams({ name })}`),
    cartoonify: (body) => postForm("/api/cartoonify", body),
    /* Keep the photo as the face reference with no cartoon: free, one step. */
    keepPhoto: (body) => postForm("/api/photo", body),
    choose: (generationId, index) => {
      const body = new FormData();
      body.append("index", String(index));
      return postForm(`/api/cartoonify/${generationId}/choose`, body);
    },
    /* Is this draft still on the server? Drafts expire after a day. */
    async draftAlive(generationId) {
      try {
        const response = await fetch(draftImageUrl(generationId), { cache: "no-store" });
        return response.ok;
      } catch {
        return false;
      }
    },
    /* The stored original photo, so a retry after a reload needs no re-upload. */
    async draftPhoto(generationId) {
      const response = await fetch(draftImageUrl(generationId, "photo"), { cache: "no-store" });
      if (!response.ok) throw requestError("That photo expired — add it again.", response.status);
      return response.blob();
    },
    startBook: (body) => postForm("/api/book/start", body),
    /* The remembered child: keep the star, use the saved portrait, forget it. */
    rememberChild: (body) => postForm("/api/child-profile", body),
    useSavedChild: (body) => postForm("/api/child-profile/use", body),
    forgetChild: () => deleteResource("/api/child-profile"),
  };
}

/* One existing book: poll it, edit it, throw it away. */
export function createBookClient(bookId) {
  return {
    status: () => getJson(`/api/book/${bookId}`),
    edit: (body) => postForm(`/api/book/${bookId}/edit`, body),
    remove: () => deleteResource(`/api/book/${bookId}`),
    cartoonify: (body) => postForm("/api/cartoonify", body),
  };
}
