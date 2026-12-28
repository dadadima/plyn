//! The Search store's catalog lane (discussion #1659): Plex's own catalog (Discover) for the
//! settled query, as one shelf of the titles none of the user's servers holds, meant to be drawn
//! after the servers' shelves. This is the data path only; no screen draws the shelf yet
//! (`docs/search.md` §2, "The catalog lane").
//!
//! **One job per query generation.** Once the query has settled ([`super::terms`] passes and the
//! debounce is over) and the Bridge handed the step an account ([`super::SearchInput::account`]),
//! the pump emits ONE [`StoreJob::SearchCatalog`](crate::stores::StoreJob::SearchCatalog): the identity, the trimmed query, the request
//! limit ([`CATALOG_LIMIT`]), the `ClientKeys` of the pass and the live server slots, addressed by
//! the query's generation. Its body ([`finish_search_catalog_job`]) asks plex.tv through the
//! Watchlist's gated transport ([`AccountClient::catalog_search`]), then asks every slot which of
//! the hits it holds with the Watchlist's own guid match ([`match_on`]), and keeps the hits no
//! server holds ([`hits_of`]): a held title is on a server shelf already, so it is the dedupe, and
//! it is done against the servers' guids, not against their titles.
//!
//! **The lane is the catalog's alone.** It has its own state ([`CatalogLane`]), its own mailbox on
//! the adapter ([`CatalogMailbox`], monotone on the generation) and its own publication
//! (`SearchState::catalog`). A failed read leaves no shelf and touches neither `State` nor a server
//! shelf, and the server shelves publish whether the catalog job is out or not. A landing is taken
//! only for the generation on screen; a supersede (a keystroke, a roster or favourites move, a
//! reset) clears the shelf and puts the lane back to [`CatalogLane::Idle`], and the adapter's
//! rotation on `SearchCmd::Reset` retires the mailbox a job emitted before it answers into.
//!
//! **A refusal is owed again, a failure is not.** A job the runner never started answers
//! `NotStarted` through the port's `refused`, and the lane asks again after the store's
//! [`super::RETRY_FRAMES`]. A read that ran and failed (offline, a refused credential, the dev-build
//! read gate, an unreadable body) is the generation's answer: no shelf, and no timer asks again
//! (the catalog page's rule, `stores/catalog.rs`). The next query asks afresh.
//!
//! Nothing here logs the query, a title or the credential: [`SearchCatalogReq`]'s `Debug` shows
//! the query as a character count, and the plex layer's transport logs the endpoint shape only.

use super::{search_addr, terms, Addr, Arc, Job, Mutex, Port, SearchAdapter, SearchInput, SearchState, RETRY_FRAMES};
use crate::watchlist::model::{Asked, Kind, TileState};
use crate::watchlist::{decode_hex, match_on, Answer, GuidLookup, WatchlistAuth};
use plx_plex::plex::account::AccountClient;
use plx_plex::plex::watchlist::{WatchItem, WatchKind, WatchlistError};
use plx_plex::plex::{Client, ClientKeys, GuidKind, GuidLookupError, GuidMatch, KeyedClients, ServerId};
use std::panic::{catch_unwind, AssertUnwindSafe};

/// Titles one catalog search asks Plex for. The service does not page (`X-Plex-Container-Start` and
/// `-Size` are ignored, measured 2026-12-28) and counts `limit` in total with a floor of 10, so this
/// is the whole of what the lane can show for a query: a cap on reachable content, registered as
/// one in `ci/list-caps.ini`.
pub const CATALOG_LIMIT: u32 = 20;

/// One catalog title no reachable server was found to hold.
#[derive(Clone, Debug, PartialEq)]
pub struct CatalogHit {
    /// The Discover id (24 hex digits, decoded once): what the catalog page and the Watchlist take.
    pub hex: [u8; 12],
    /// `plex://movie/<hex>` or `plex://show/<hex>`.
    pub guid: String,
    pub kind: Kind,
    /// Empty when the service sent none.
    pub title: String,
    pub year: Option<i32>,
    /// The poster, an ABSOLUTE URL (`image.tmdb.org`, `metadata-static.plex.tv`,
    /// `m.media-amazon.com` were seen), for a reachable server's photo transcoder to render
    /// ([`CatalogShelf::art`]); empty when the service sent none.
    pub thumb: String,
    /// [`TileState::NotOnAnyServer`] when every slot asked answered that it does not hold the
    /// title, else [`TileState::Unknown`] (a slot did not answer, or there was none to ask). A held
    /// title is never a hit.
    pub state: TileState,
}

/// The lane's publication: the hits in Plex's order, and the server whose photo transcoder renders
/// their absolute artwork: the first live slot (in roster order) that had answered the query when
/// the shelf was published or first could be given one, kept for the generation. `None` while no
/// server has answered.
#[derive(Clone, Debug, PartialEq)]
pub struct CatalogShelf {
    pub hits: Vec<CatalogHit>,
    pub art: Option<ServerId>,
}

/// The catalog hits of one search: `items` in their order, each once, without the titles a server
/// holds. `answers` is what each slot in `asked` said of the guids (the Watchlist's match); a title
/// a slot holds is dropped, one every asked slot answered absent is [`TileState::NotOnAnyServer`],
/// and one some slot was silent about stays, [`TileState::Unknown`]. An item that is not a movie or
/// a show, or carries no usable id, is dropped. Pure.
pub fn hits_of(items: &[WatchItem], answers: &[Answer], asked: &[ServerId]) -> Vec<CatalogHit> {
    let mut seen = std::collections::HashSet::new();
    items.iter().filter_map(|item| {
        let kind = kind_of(item.kind?)?;
        let hex = decode_hex(&item.hex)?;
        if !seen.insert(hex) {
            return None;
        }
        let said = |sid: ServerId| answers.iter().filter(move |(g, s, _)| *g == item.guid && *s == sid).map(|(_, _, a)| a);
        if asked.iter().any(|&sid| said(sid).any(|a| matches!(a, Asked::Held(..)))) {
            return None;
        }
        let absent = !asked.is_empty() && asked.iter().all(|&sid| said(sid).any(|a| matches!(a, Asked::Absent)));
        Some(CatalogHit {
            hex,
            guid: item.guid.clone(),
            kind,
            title: item.title.clone().unwrap_or_default(),
            year: item.year,
            thumb: item.thumb.clone().unwrap_or_default(),
            state: if absent { TileState::NotOnAnyServer } else { TileState::Unknown },
        })
    }).collect()
}

fn kind_of(kind: WatchKind) -> Option<Kind> {
    match kind {
        WatchKind::Movie => Some(Kind::Movie),
        WatchKind::Show => Some(Kind::Show),
        WatchKind::Other => None,
    }
}

/// Where the lane stands for the query on screen. Main thread only; the generation each phase is
/// about rides in it, and a supersede puts it back to `Idle`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum CatalogLane {
    /// Nothing asked for the current generation: the next settled pump with an account asks.
    Idle,
    /// The job for generation `gen` is out (on the outbox, parked or running).
    Asked { gen: u32 },
    /// The runner refused generation `gen`'s job; it is asked again when `wait` reaches zero.
    Owed { gen: u32, wait: u32 },
    /// Generation `gen` has its answer: a shelf, or a failure that left none.
    Done { gen: u32 },
}

/// The one request a [`StoreJob::SearchCatalog`](crate::stores::StoreJob::SearchCatalog) carries, captured by the step: who asks
/// ([`WatchlistAuth`], from the Bridge's input), the trimmed query and the limit, and the key
/// snapshot and live slots the guid match reads through. The generation is the job's address.
#[derive(Clone)]
pub struct SearchCatalogReq {
    pub(super) auth: WatchlistAuth,
    pub(super) q: String,
    pub(super) limit: u32,
    pub(super) keys: ClientKeys,
    pub(super) servers: Vec<ServerId>,
}

impl PartialEq for SearchCatalogReq {
    /// [`WatchlistAuth`] has no `PartialEq` of its own (it carries a credential): two requests are
    /// equal when they ask the same thing as the same identity over the same servers.
    fn eq(&self, other: &Self) -> bool {
        self.q == other.q && self.limit == other.limit && self.keys == other.keys && self.servers == other.servers
            && self.auth.client_id == other.auth.client_id && self.auth.credential == other.auth.credential
            && self.auth.generation == other.auth.generation
    }
}

impl std::fmt::Debug for SearchCatalogReq {
    /// Never the credential, and the query only as its length.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "SearchCatalogReq(q[{}ch] limit {} servers {:?} gen {})",
            self.q.chars().count(), self.limit, self.servers, self.auth.generation)
    }
}

/// A catalog job's answer, opaque to the runner: the hits, or `None` for a read that failed.
pub struct SearchCatalogAnswer(Option<Vec<CatalogHit>>);

/// What reaches the catalog mailbox.
pub(super) enum CatalogOutcome {
    /// The read ran: its hits, or `None` when it failed (or panicked).
    Read(Option<Vec<CatalogHit>>),
    /// The runner never started the job: nothing was asked, and the lane owes the request.
    NotStarted,
}

pub(super) struct CatalogMail {
    pub(super) gen: u32,
    pub(super) outcome: CatalogOutcome,
}

/// The adapter's catalog mailbox: one slot, MONOTONE on the generation, so a slow answer for an
/// older query never replaces a newer one the pump has not taken yet.
#[derive(Default)]
pub(super) struct CatalogMailbox {
    mail: Mutex<Option<CatalogMail>>,
}

impl CatalogMailbox {
    fn post(&self, mail: CatalogMail) {
        let mut slot = self.mail.lock().unwrap_or_else(|e| e.into_inner());
        if slot.as_ref().is_none_or(|old| old.gen <= mail.gen) {
            *slot = Some(mail);
        }
    }

    pub(super) fn take(&self) -> Option<CatalogMail> {
        self.mail.lock().unwrap_or_else(|e| e.into_inner()).take()
    }

    pub(super) fn clear(&self) {
        self.take();
    }

    #[cfg(test)]
    pub(super) fn has_mail(&self) -> bool {
        self.mail.lock().unwrap_or_else(|e| e.into_inner()).is_some()
    }
}

/// Where a catalog job's ONE answer goes: the catalog mailbox of the adapter the job was emitted
/// from. A store reset since rotated its adapter, so this still reaches the retired one, which
/// nobody pumps. Two ports are equal when they reach the same adapter.
#[derive(Clone)]
pub struct SearchCatalogPort {
    adapter: Arc<SearchAdapter>,
}

impl SearchCatalogPort {
    pub(super) fn to(adapter: &Arc<SearchAdapter>) -> Self {
        Self { adapter: Arc::clone(adapter) }
    }
}

impl PartialEq for SearchCatalogPort {
    fn eq(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.adapter, &other.adapter)
    }
}

impl std::fmt::Debug for SearchCatalogPort {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "SearchCatalogPort({:p})", Arc::as_ptr(&self.adapter))
    }
}

impl Port<SearchCatalogAnswer> for SearchCatalogPort {
    /// The read's answer, stamped with the generation it was asked for.
    fn done(&self, addr: Addr, out: SearchCatalogAnswer) {
        self.adapter.catalog.post(CatalogMail { gen: addr.req.0, outcome: CatalogOutcome::Read(out.0) });
    }

    /// The job was never started: say so under its generation, which owes the request again.
    fn refused(&self, addr: Addr) {
        self.adapter.catalog.post(CatalogMail { gen: addr.req.0, outcome: CatalogOutcome::NotStarted });
    }
}

/// Everything a catalog job asks of the outside world: the plex.tv search and, through the
/// supertrait, which of its titles a server holds. WORKER THREAD only; production is the live
/// transport [`finish_search_catalog_job`] builds, a test passes a script.
pub trait CatalogSearchIo: GuidLookup {
    fn search(&self, auth: &WatchlistAuth, q: &str, limit: u32) -> Result<Vec<WatchItem>, WatchlistError>;
}

/// The live transport: the search through the Watchlist's gated transport as the captured identity
/// (after the runner's lease check, as every Watchlist call), the guid lookup through the clients
/// the captured keys still name. Worker transport; the store never calls it while stepping.
struct LiveCatalogSearchIo<'a> {
    clients: KeyedClients<'a>,
    lease: fn(&WatchlistAuth) -> bool,
}

impl CatalogSearchIo for LiveCatalogSearchIo<'_> {
    fn search(&self, auth: &WatchlistAuth, q: &str, limit: u32) -> Result<Vec<WatchItem>, WatchlistError> {
        if !(self.lease)(auth) {
            return Err(WatchlistError::Unauthorized);
        }
        let client = AccountClient::new(&auth.client_id, Some(&auth.credential));
        let mut transport = client.watchlist_transport();
        client.catalog_search(q, limit, &mut transport)
    }
}

impl GuidLookup for LiveCatalogSearchIo<'_> {
    fn find(&self, sid: ServerId, kind: GuidKind, guids: &[String]) -> Result<Vec<GuidMatch>, GuidLookupError> {
        self.clients.find(sid, kind, guids)
    }
}

/// The job's IO body: search, match against every captured slot, and post the hits to `port`.
/// `lookup` is the registry read the runner injects (the guid match reaches a server only through
/// the client the step's keys still name), `lease` the runner's check that the identity is still the
/// seated one. The answer is posted OUTSIDE the `catch_unwind` guard, so a read that panics lands as
/// a failure and never as a missing answer.
///
/// WORKER THREAD.
pub fn finish_search_catalog_job(port: &SearchCatalogPort, addr: Addr,
    lookup: fn(ServerId) -> Option<&'static Client>, lease: fn(&WatchlistAuth) -> bool, req: SearchCatalogReq) {
    let io = LiveCatalogSearchIo { clients: KeyedClients::new(&req.keys, lookup), lease };
    finish_search_catalog_with(port, addr, &io, &req);
}

/// [`finish_search_catalog_job`] over any [`CatalogSearchIo`]: what a data test runs a job with.
pub(super) fn finish_search_catalog_with(port: &SearchCatalogPort, addr: Addr, io: &dyn CatalogSearchIo,
    req: &SearchCatalogReq) {
    let hits = catch_unwind(AssertUnwindSafe(|| catalog_hits(io, req))).unwrap_or_else(|_| {
        plx_base::eventlog::log("search: the catalog read panicked; the lane shows nothing");
        None
    });
    port.done(addr, SearchCatalogAnswer(hits));
}

fn catalog_hits(io: &dyn CatalogSearchIo, req: &SearchCatalogReq) -> Option<Vec<CatalogHit>> {
    let items = io.search(&req.auth, &req.q, req.limit).ok()?;
    let rows: Vec<(String, Kind)> = items.iter()
        .filter_map(|item| Some((item.guid.clone(), kind_of(item.kind?)?)))
        .collect();
    let answers: Vec<Answer> = req.servers.iter().flat_map(|&sid| match_on(io, sid, &rows)).collect();
    Some(hits_of(&items, &answers, &req.servers))
}

/// The lane's part of one pump, after the sources' sweep: count a refused request's wait down and
/// ask when the lane is due, take the landing (the current generation's only), and give a published
/// shelf its art server once one has answered. The refusal a pump takes holds the full
/// [`RETRY_FRAMES`] from the pump after it, as a source's does. Returns whether the publication
/// changed.
pub(super) fn step_lane(state: &mut SearchState, adapter: &Arc<SearchAdapter>, input: &SearchInput<'_>) -> bool {
    let qlen = state.query().trim().chars().count();
    let mut changed = false;
    match state.catalog_lane {
        CatalogLane::Owed { gen, wait } if wait > 1 => state.catalog_lane = CatalogLane::Owed { gen, wait: wait - 1 },
        CatalogLane::Owed { .. } | CatalogLane::Idle => ask(state, adapter, input),
        CatalogLane::Asked { .. } | CatalogLane::Done { .. } => {}
    }
    if let Some(mail) = adapter.catalog.take() {
        // a landing for another generation is news about a query no longer on screen
        if state.catalog_lane == (CatalogLane::Asked { gen: mail.gen }) && mail.gen == state.gen {
            match mail.outcome {
                CatalogOutcome::Read(Some(hits)) => {
                    plx_base::eventlog::log(&format!("search: q[{qlen}ch] catalog landed, {} title(s) on no server", hits.len()));
                    state.catalog = Some(Arc::new(CatalogShelf { hits, art: art_server(state) }));
                    state.catalog_lane = CatalogLane::Done { gen: mail.gen };
                    changed = true;
                }
                CatalogOutcome::Read(None) => {
                    plx_base::eventlog::log(&format!("search: q[{qlen}ch] catalog read failed; no catalog shelf"));
                    state.catalog_lane = CatalogLane::Done { gen: mail.gen };
                }
                CatalogOutcome::NotStarted => {
                    plx_base::eventlog::log(&format!("search: q[{qlen}ch] catalog not started, retry in {RETRY_FRAMES}f"));
                    state.catalog_lane = CatalogLane::Owed { gen: mail.gen, wait: RETRY_FRAMES };
                }
            }
        }
    }
    if state.catalog.as_ref().is_some_and(|shelf| shelf.art.is_none()) {
        if let Some(art) = art_server(state) {
            if let Some(shelf) = state.catalog.as_mut() {
                Arc::make_mut(shelf).art = Some(art);
                changed = true;
            }
        }
    }
    changed
}

/// Emit the catalog job the current generation is owed, if it can be asked now: a settled real
/// query and an account to ask as. Otherwise the lane stays as it is and a later pump asks.
fn ask(state: &mut SearchState, adapter: &Arc<SearchAdapter>, input: &SearchInput<'_>) {
    if state.armed {
        return; // still settling: the keystroke burst is not over
    }
    let (Some(q), Some(auth)) = (terms(state.query()), input.account) else { return };
    let q = q.to_string();
    let gen = state.gen;
    let servers: Vec<ServerId> = state.live.iter().map(|&i| ServerId::from_raw(i as u16)).collect();
    plx_base::eventlog::log(&format!("search: q[{}ch] asking the catalog limit={CATALOG_LIMIT} over {} server(s)",
        q.chars().count(), servers.len()));
    state.jobs.push(crate::stores::StoreJob::SearchCatalog(
        Job { addr: search_addr(gen), req: SearchCatalogReq { auth: auth.clone(), q, limit: CATALOG_LIMIT,
            keys: input.keys.clone(), servers } },
        SearchCatalogPort::to(adapter),
    ));
    state.catalog_lane = CatalogLane::Asked { gen };
}

/// The first live slot, in roster order, that has answered the query on screen.
fn art_server(state: &SearchState) -> Option<ServerId> {
    state.live.iter().copied()
        .find(|&i| super::source(state, i).status == super::Status::Answered)
        .map(|i| ServerId::from_raw(i as u16))
}
