type Entry<T> = { value: T; revision: string; expires: number; bytes: number };

/** Small, session-only cache. Financial details never enter browser storage. */
export class JobDetailCache<T> {
  private entries = new Map<string, Entry<T>>();
  private scope = "";
  constructor(private now = () => Date.now(), private ttl = 120_000,
    private capacity = 4, private byteLimit = 12 * 1024 * 1024) {}

  setScope(scope: string) {
    if (scope !== this.scope) { this.clear(); this.scope = scope; }
  }
  clear() { this.entries.clear(); }
  get(key: string, revision: string): T | undefined {
    const entry = this.entries.get(key);
    if (!entry) return undefined;
    if (entry.revision !== revision || entry.expires <= this.now()) {
      this.entries.delete(key); return undefined;
    }
    this.entries.delete(key); this.entries.set(key, entry);
    return entry.value;
  }
  set(key: string, revision: string, value: T) {
    this.entries.delete(key);
    const bytes = new TextEncoder().encode(JSON.stringify(value)).byteLength;
    if (bytes > this.byteLimit) return;
    this.entries.set(key, { value, revision, expires: this.now() + this.ttl, bytes });
    let total = [...this.entries.values()].reduce((sum, entry) => sum + entry.bytes, 0);
    while (this.entries.size > this.capacity || total > this.byteLimit) {
      const oldest = this.entries.keys().next().value;
      if (oldest === undefined) break;
      total -= this.entries.get(oldest)!.bytes; this.entries.delete(oldest);
    }
  }
}
