self.onmessage = async ({ data: { id, buffer } }) => {
  try {
    const digest = await crypto.subtle.digest("SHA-256", buffer);
    self.postMessage({ id, buffer, digest }, [buffer, digest]);
  } catch (e) {
    self.postMessage({ id, error: String(e?.message ?? e) });
  }
};
