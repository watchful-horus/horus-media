<script>
  // Ranked lists under the server cards on Activity: plays per user, most watched and most popular movies and
  // shows, the latest plays, libraries, and the most streams at once, for the last N days.
  import { api } from './api.js'

  // `reload` changes when the person presses Refresh now; the lists are not reloaded by the
  // automatic refresh, because history changes slowly.
  let { reload = 0 } = $props()

  const PERIODS = [[7, '7 days'], [30, '30 days'], [90, '90 days'], [365, '1 year']]
  const KEY = 'horus.activity.statsDays'
  function savedDays() {
    try {
      const v = Number(localStorage.getItem(KEY))
      return PERIODS.some(([n]) => n === v) ? v : 30
    } catch {
      return 30
    }
  }
  let days = $state(savedDays())
  function pick(n) {
    days = n
    try { localStorage.setItem(KEY, String(n)) } catch { /* private mode: not remembered */ }
  }

  // Local calendar dates as YYYY-MM-DD.
  const iso = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10)

  let watch = $state(null)
  let asked = 0
  async function load(n) {
    const mine = ++asked
    const end = new Date()
    const start = new Date(end)
    start.setDate(start.getDate() - (n - 1))
    try {
      const found = await api.watch(iso(start), iso(end))
      if (mine === asked) watch = found // a slower, older answer does not replace a newer one
    } catch {
      if (mine === asked) watch = null // the rest of the page still shows without the lists
    }
  }
  $effect(() => {
    reload // read so that Refresh now loads again
    load(days)
  })

  const when = (ts) => new Date(ts).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
  const lists = $derived.by(() => {
    if (!watch || !watch.total_plays) return []
    const ranked = (rows) => rows.map((r) => ({ name: r.name, value: r.count.toLocaleString() }))
    const peak = watch.concurrent
    const together = [['streams', 'Streams'], ['transcode', 'Transcodes'],
      ['direct_stream', 'Direct streams'], ['direct_play', 'Direct plays']]
      .map(([key, name]) => ({
        name, value: peak[key].count.toLocaleString(),
        hint: peak[key].at ? `First reached ${when(peak[key].at)}` : undefined,
      }))
    const missing = watch.without_library
    const libraryNote = !missing ? null
      : `${missing.toLocaleString()} ${missing === 1 ? 'play has' : 'plays have'} no library recorded. ` +
        'Older and imported plays were recorded without one; an admin can look them up with Fill in libraries under Settings > Servers.'
    return [
      { title: 'Most active users', unit: 'plays', rows: ranked(watch.users) },
      { title: 'Most watched movies', unit: 'plays', rows: ranked(watch.movies.watched) },
      { title: 'Most popular movies', unit: 'users', rows: ranked(watch.movies.popular) },
      { title: 'Most watched TV shows', unit: 'plays', rows: ranked(watch.shows.watched) },
      { title: 'Most popular TV shows', unit: 'users', rows: ranked(watch.shows.popular) },
      { title: 'Recently watched', unit: '',
        rows: watch.recent.map((r) => ({ name: r.title, sub: `${r.user}, ${when(r.started_at)}` })) },
      { title: 'Most active libraries', unit: 'plays', rows: ranked(watch.libraries), note: libraryNote,
        keep: missing > 0 },
      { title: 'Most concurrent streams', unit: peak.streams.at ? when(peak.streams.at) : '',
        rows: peak.streams.count ? together : [] },
    ].filter((l) => l.rows.length || l.keep)
  })
</script>

{#if watch}
  <div class="top">
    <h2>Watch statistics</h2>
    <div class="seg" role="group" aria-label="Period">
      {#each PERIODS as [n, text]}
        <button class:on={days === n} onclick={() => pick(n)}>{text}</button>
      {/each}
    </div>
  </div>
  {#if lists.length === 0}
    <p class="muted none">Nothing was played in the last {days} days.</p>
  {:else}
    <div class="lists">
      {#each lists as list (list.title)}
        <section class="card">
          <div class="head"><h3>{list.title}</h3><span class="muted unit">{list.unit}</span></div>
          <ol class="rank">
            {#each list.rows as row, i}
              <li title={row.hint}>
                <span class="pos">{i + 1}</span>
                <span class="what">
                  <span class="name" title={row.name}>{row.name}</span>
                  {#if row.sub}<span class="name sub">{row.sub}</span>{/if}
                </span>
                {#if row.value !== undefined}<span class="num">{row.value}</span>{/if}
              </li>
            {/each}
          </ol>
          {#if list.note}<p class="muted note">{list.note}</p>{/if}
        </section>
      {/each}
    </div>
  {/if}
{/if}

<style>
  .top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 8px 16px; margin: 24px 0 10px; }
  .top h2 { margin: 0; font-size: 16px; }
  .seg { display: flex; gap: 6px; }
  .seg button { padding: 3px 10px; font-size: 13px; }
  button.on { border-color: var(--accent); color: var(--accent); font-weight: 600; }
  .none { margin: 0 0 16px; }
  .lists { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 16px;
    margin-bottom: 16px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 14px 18px; min-width: 0; }
  .head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }
  h3 { margin: 0 0 6px; font-size: 15px; }
  .unit { font-size: 12.5px; white-space: nowrap; }
  .note { margin: 6px 0 0; font-size: 12.5px; }
  .rank { list-style: none; margin: 0; padding: 0; font-size: 13.5px; }
  .rank li { display: grid; grid-template-columns: 18px minmax(0, 1fr) auto; gap: 8px;
    align-items: baseline; padding: 4px 0; border-bottom: 1px solid var(--border); }
  .rank li:last-child { border-bottom: 0; }
  .pos { color: var(--muted); text-align: right; font-variant-numeric: tabular-nums; }
  .what { min-width: 0; }
  .name { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .sub { color: var(--muted); font-size: 12.5px; }
  .num { font-weight: 600; font-variant-numeric: tabular-nums; }
  @media (max-width: 720px) {
    .seg { width: 100%; }
    .seg button { flex: 1 1 0; padding: 6px 2px; white-space: nowrap; }
    .card { padding: 12px 14px; }
  }
</style>
