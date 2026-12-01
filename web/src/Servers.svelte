<script>
  import { onDestroy, onMount } from 'svelte'
  import { api } from './api.js'

  let servers = $state([])
  let results = $state({}) // id -> test result for saved servers
  let form = $state({ type: 'plex', name: '', url: '', token: '' })
  let formResult = $state(null)
  let message = $state(null)
  let busy = $state(false)

  // "Sign in with Plex": idle -> waiting (sign-in open in another tab) -> choose a server
  let link = $state({ phase: 'idle', pinId: null, authUrl: '', servers: [], picks: {} })
  let showShared = $state(false)
  let shown = $derived(link.servers.filter((s) => s.owned || showShared))
  let sharedCount = $derived(link.servers.filter((s) => !s.owned).length)
  let timer = null
  const stopPolling = () => { clearInterval(timer); timer = null }
  onDestroy(stopPolling)

  async function startLink() {
    // Opened synchronously from the click so popup blockers allow it.
    const win = window.open('', '_blank')
    message = null
    try {
      const { pin_id, auth_url } = await api.plexLinkStart()
      link = { phase: 'waiting', pinId: pin_id, authUrl: auth_url, servers: [], picks: {} }
      if (win) win.location = auth_url
      const deadline = Date.now() + 5 * 60 * 1000
      stopPolling()
      timer = setInterval(async () => {
        try {
          const r = await api.plexLinkStatus(pin_id)
          if (r.status === 'done') {
            stopPolling()
            const picks = Object.fromEntries(r.servers.map((s) => [s.id, s.connections[0]?.url ?? '']))
            link = { ...link, phase: 'choose', servers: r.servers, picks }
          } else if (r.status === 'expired' || Date.now() > deadline) {
            stopPolling()
            link = { ...link, phase: 'idle' }
            message = 'Plex sign-in timed out. Please try again.'
          }
        } catch (e) {
          stopPolling()
          link = { ...link, phase: 'idle' }
          message = e.message
        }
      }, 2000)
    } catch (e) {
      win?.close()
      message = e.message
    }
  }

  function cancelLink() {
    stopPolling()
    link = { phase: 'idle', pinId: null, authUrl: '', servers: [], picks: {} }
  }

  const addFromPlex = (s) =>
    guard(async () => {
      await api.plexLinkAdd(link.pinId, { resource_id: s.id, url: link.picks[s.id] })
      link = { ...link, servers: link.servers.filter((x) => x.id !== s.id) }
      await load()
      justAdded()
      if (link.servers.length === 0) cancelLink()
      else if (shown.length === 0 && !showShared) message = 'Added. Only shared servers are left; tick the box above to see them.'
    })

  const PLACEHOLDER = { plex: 'http://host:32400', emby: 'http://host:8096', jellyfin: 'http://host:8096' }
  const PRODUCT = { plex: 'Plex', emby: 'Emby', jellyfin: 'Jellyfin' }

  async function load() {
    servers = await api.servers()
  }
  onMount(() => guard(load))

  async function guard(fn) {
    busy = true
    message = null
    try {
      await fn()
    } catch (e) {
      message = e.message
    } finally {
      busy = false
    }
  }

  const describe = (r) =>
    r.ok ? `Connected${r.version ? ' (v' + r.version + ')' : ''}` : r.error

  const testForm = () =>
    guard(async () => {
      const { type, url, token } = form
      formResult = await api.testUnsaved({ type, url, token })
    })

  const add = () =>
    guard(async () => {
      await api.addServer({ ...form })
      form = { type: form.type, name: '', url: '', token: '' }
      formResult = null
      await load()
      justAdded()
    })

  const testSaved = (id) =>
    guard(async () => {
      results[id] = await api.testSaved(id)
    })

  let imported = $state({}) // server id -> message after an import
  let next = $state(null) // the server just added, while its "what now" hint is showing
  const justAdded = () => { next = servers.length ? servers[servers.length - 1].id : null }
  const importHistory = (s) => {
    if (!confirm(`Import ${s.name}'s past plays into Horus? Nothing changes on the server. You only need to do this once; running it again adds nothing new.`)) return
    guard(async () => {
      try {
        const r = await api.importHistory(s.id)
        imported[s.id] = { ok: true, text: `Imported ${r.added} past play${r.added === 1 ? '' : 's'} (${r.skipped} already in Horus).` }
      } catch (e) {
        imported[s.id] = { ok: false, text: e.message }
      }
    })
  }
  // Plays recorded before Horus kept the library (and imported ones) have none: look each
  // title up in the server's own film and show lists.
  const fillLibraries = (s) => {
    if (!confirm(`Look up the library of ${s.name}'s plays that have none? Horus reads the film and show titles from the server and changes nothing on it.`)) return
    guard(async () => {
      try {
        const r = await api.fillLibraries(s.id)
        const n = (count, one, many) => `${count.toLocaleString()} ${count === 1 ? one : many}`
        const left = [
          r.not_found ? `${r.not_found.toLocaleString()} not found on the server` : '',
          r.several ? `${r.several.toLocaleString()} in more than one library` : '',
          r.other ? `${r.other.toLocaleString()} neither a film nor an episode` : '',
        ].filter(Boolean).join(', ')
        imported[s.id] = {
          ok: true,
          text: r.checked === 0 ? 'Every play already has its library.'
            : `Library filled in for ${n(r.filled, 'play', 'plays')} of ${r.checked.toLocaleString()} without one.` +
              (left ? ` Left as they are: ${left}.` : ''),
        }
      } catch (e) {
        imported[s.id] = { ok: false, text: e.message }
      }
    })
  }

  let renaming = $state(null) // { id, name } while a server's name is being edited
  // After a tick, so the box already holds the current name when it is selected.
  const focusSelect = (el) => { setTimeout(() => { el.focus(); el.select() }) }
  const saveName = () =>
    guard(async () => {
      await api.renameServer(renaming.id, renaming.name)
      renaming = null
      await load()
    })

  const remove = (s) => {
    if (!confirm(`Remove ${s.name}? Horus will stop monitoring it. Nothing changes on the server.`)) return
    guard(async () => {
      await api.deleteServer(s.id)
      await load()
    })
  }
</script>

<section class="card">
  <h2>Connected servers</h2>
  {#if servers.length === 0}
    <p class="muted">None yet. Add one below.</p>
  {/if}
  {#each servers as s (s.id)}
    {#if next === s.id}
      <div class="next">
        <strong>{s.name} is added.</strong> Horus now records every play on it, and the Activity page shows what is playing.
        To bring in plays from before today, import its history now (once is enough).
        <div class="actions">
          <button class="primary" disabled={busy} onclick={() => { const x = s; next = null; importHistory(x) }}>Import history</button>
          <button onclick={() => (next = null)}>Not now</button>
        </div>
      </div>
    {/if}
    <div class="row">
      <div>
        {#if renaming?.id === s.id}
          <form class="inline" onsubmit={(e) => { e.preventDefault(); saveName() }}>
            <input use:focusSelect bind:value={renaming.name} maxlength="80" aria-label="New name for {s.name}" required />
            <button class="primary" disabled={busy || !renaming.name.trim()}>Save</button>
            <button type="button" onclick={() => (renaming = null)}>Cancel</button>
          </form>
        {:else}
          <strong>{s.name}</strong> <span class="type">{s.type}</span>
        {/if}
        <div class="muted small">{s.url}</div>
        {#if results[s.id]}
          <div class="small" class:ok={results[s.id].ok} class:bad={!results[s.id].ok}>
            {describe(results[s.id])}
          </div>
        {/if}
        {#if imported[s.id]}
          <div class="small" class:ok={imported[s.id].ok} class:bad={!imported[s.id].ok}>{imported[s.id].text}</div>
        {/if}
        <div class="muted small note">
          {#if s.type !== 'plex'}
            To import {PRODUCT[s.type]}'s past plays, install the Playback Reporting plugin in {PRODUCT[s.type]} (Dashboard &gt; Plugins &gt; {s.type === 'emby' ? 'Catalogue' : 'Catalog'}).
            It only has plays from after it was installed.
            Import once, soon after adding the server: {PRODUCT[s.type]} may name a play differently than Horus saw it live, so a play recorded both ways can count twice.
          {:else}
            <strong>Import history</strong> copies this server's past plays into Horus. Do it once, right after adding the server.
            Running it again won't add duplicates, but there is nothing new to gain.
          {/if}
        </div>
      </div>
      <div class="actions">
        <button disabled={busy} onclick={() => testSaved(s.id)}>Test</button>
        <button disabled={busy} onclick={() => importHistory(s)} title={s.type !== 'plex' ? 'Needs the Playback Reporting plugin' : 'Reads the history Plex keeps'}>Import history</button>
        <button disabled={busy} onclick={() => fillLibraries(s)} title="Finds the library of plays recorded without one, for Most active libraries on the Activity page">Fill in libraries</button>
        <button disabled={busy} onclick={() => (renaming = { id: s.id, name: s.name })}>Rename</button>
        <button disabled={busy} onclick={() => remove(s)}>Remove</button>
      </div>
    </div>
  {/each}
</section>

<section class="card">
  <h2>Add a Plex server</h2>
  {#if link.phase === 'idle'}
    <p class="muted small">
      The easiest way: sign in with your Plex account and pick a server. Horus reads from it; the only action it can take is stopping a stream when an admin presses Stop.
    </p>
    <button class="primary" disabled={busy} onclick={startLink}>Sign in with Plex</button>
  {:else if link.phase === 'waiting'}
    <p>Waiting for you to sign in on plex.tv...</p>
    <p class="muted small">
      A new tab should have opened. If not,
      <a href={link.authUrl} target="_blank" rel="noopener noreferrer">open the sign-in page</a>.
    </p>
    <button onclick={cancelLink}>Cancel</button>
  {:else}
    <p class="muted small">Signed in. Choose how Horus should reach each server.</p>
    {#if shown.length === 0}<p class="muted">No Plex servers of your own found on this account.</p>{/if}
    {#if sharedCount > 0}
      <label class="check">
        <input type="checkbox" bind:checked={showShared} />
        Also show {sharedCount} server{sharedCount === 1 ? '' : 's'} shared with me
      </label>
      {#if showShared}
        <p class="muted small">Plex usually only lets a server's owner see what is playing, so activity will probably not work for these.</p>
      {/if}
    {/if}
    {#each shown as s (s.id)}
      <div class="row">
        <div class="grow">
          <strong>{s.name}</strong>
          {#if !s.owned}<span class="type">shared with you</span>{/if}
          <select bind:value={link.picks[s.id]} aria-label="Address for {s.name}">
            {#each s.connections as c}
              <option value={c.url}>{c.local ? 'Local' : 'Remote'}: {c.url}</option>
            {/each}
          </select>
        </div>
        <button class="primary" disabled={busy || !link.picks[s.id]} onclick={() => addFromPlex(s)}>Add</button>
      </div>
    {/each}
    <button onclick={cancelLink}>Done</button>
  {/if}
  {#if message}<p class="bad">{message}</p>{/if}
</section>

<section class="card">
  <h2>Add a server manually</h2>
  <p class="muted small">For Emby or Jellyfin (make an API key in the server's dashboard), or a Plex server you would rather connect with a token.</p>
  <form onsubmit={(e) => { e.preventDefault(); add() }}>
    <label>Type
      <select bind:value={form.type}>
        <option value="plex">Plex</option>
        <option value="emby">Emby</option>
        <option value="jellyfin">Jellyfin</option>
      </select>
    </label>
    <label>Name <input bind:value={form.name} placeholder="Living room" required /></label>
    <label>URL <input bind:value={form.url} placeholder={PLACEHOLDER[form.type]} required /></label>
    <label>{form.type === 'plex' ? 'Plex token' : `${PRODUCT[form.type]} API key`}
      <input type="password" bind:value={form.token} autocomplete="off" required />
    </label>
    <p class="muted small">The token is stored encrypted and is never shown again.</p>
    <div class="actions">
      <button type="button" disabled={busy || !form.url || !form.token} onclick={testForm}>
        Test connection
      </button>
      <button class="primary" disabled={busy}>Add server</button>
    </div>
    {#if formResult}
      <p class:ok={formResult.ok} class:bad={!formResult.ok}>{describe(formResult)}</p>
    {/if}
    {#if message}<p class="bad">{message}</p>{/if}
  </form>
</section>

<style>
  .next { border: 1px solid var(--accent); border-radius: 8px; padding: 10px 14px; margin: 8px 0; font-size: 14px; }
  .next .actions { margin-top: 8px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 16px 20px; margin-bottom: 16px; }
  h2 { margin: 0 0 12px; font-size: 17px; }
  .row { display: flex; justify-content: space-between; align-items: center; gap: 16px;
    padding: 12px 0; border-top: 1px solid var(--border); }
  /* The text may wrap; the buttons never shrink, so every row's buttons line up. */
  .row > div:first-child { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .type { font-size: 12px; text-transform: uppercase; color: var(--muted); }
  .small { font-size: 12px; }
  .note { margin-top: 4px; max-width: 62ch; }
  .actions { display: grid; grid-template-columns: repeat(2, 120px); gap: 8px; flex: none; }
  form.inline { display: flex; gap: 8px; align-items: center; max-width: none; }
  form.inline input { flex: 1; min-width: 0; }
  .actions > button { min-width: 0; }
  /* Phones only: stack the text above its buttons instead of squeezing it into a thin column. */
  @media (max-width: 720px) {
    .row { flex-direction: column; align-items: stretch; gap: 10px; }
    .actions { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  .grow { flex: 1; display: grid; gap: 6px; }
  a { color: var(--accent); }
  .check { display: flex; align-items: center; gap: 8px; margin: 8px 0; }
  .check input { width: auto; }
  form { display: grid; gap: 12px; max-width: 460px; }
  label { display: grid; gap: 4px; font-size: 13px; color: var(--muted); }
  .ok { color: var(--ok); }
  .bad { color: var(--bad); }
</style>
