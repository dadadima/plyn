//! **Where a Detail page reads its title from.** Every read the page makes of its item and of the
//! fetch behind it goes through [`Page`], so the page has one place that says which store answers.
//! Today that is only the metadata store ([`MetadataView`]), and each method is a straight
//! delegation to it: the page behaves exactly as it did when it read the view directly.
//!
//! The point of the seam is discussion #1659's unified Detail: a title no server holds is drawn by
//! this same page, read from the catalog instead of a server, and only this type has to learn the
//! second source.

use plx_data::metadata::{Detail, DetailSlot, MetadataView, PreplayPick};
use plx_machine::machine::Cx;
use plx_plex::plex::{MediaId, ServerId};

use crate::registry::MetadataLike;

/// The page's read side for one step or draw. `Copy`, like the view it wraps.
#[derive(Clone, Copy)]
pub struct Page<'a> {
    meta: MetadataView<'a>,
}

impl<'a> From<MetadataView<'a>> for Page<'a> {
    fn from(meta: MetadataView<'a>) -> Self {
        Self { meta }
    }
}

impl<'a> Page<'a> {
    /// The host's read side for this frame.
    pub fn of<H: MetadataLike>(cx: &Cx<'a, H>) -> Self {
        Self::from(H::metadata(cx))
    }

    pub fn current(&self) -> Option<&'a Detail> {
        self.meta.current()
    }

    pub fn detail_slot(&self, sid: ServerId, rk: &str) -> DetailSlot<'a> {
        self.meta.detail_slot(sid, rk)
    }

    pub fn detail_request_status(&self, sid: ServerId, rk: &str) -> Option<bool> {
        self.meta.detail_request_status(sid, rk)
    }

    pub fn detail_generation(&self) -> u32 {
        self.meta.detail_generation()
    }

    pub fn detail_loading(&self) -> bool {
        self.meta.detail_loading()
    }

    pub fn season_loading(&self) -> bool {
        self.meta.season_loading()
    }

    pub fn has_preplay_tracks(&self, sid: ServerId, rk: &str, version: Option<MediaId>) -> bool {
        self.meta.has_preplay_tracks(sid, rk, version)
    }

    pub fn alt_available(&self, sid: ServerId, rk: &str) -> bool {
        self.meta.alt_available(sid, rk)
    }

    pub fn picks_of(&self, sid: ServerId, rk: &str) -> Vec<PreplayPick> {
        self.meta.picks_of(sid, rk)
    }
}

#[cfg(test)]
mod tests {
    /// **Every read the Detail page makes goes through [`super::Page`]**: no file of the page names the
    /// host's metadata view directly, so a second source (a catalog title) is one type's change.
    #[test]
    fn the_detail_page_reads_its_title_only_through_page() {
        let files: &[(&str, &str)] = &[
            ("mod.rs", include_str!("mod.rs")),
            ("episodes.rs", include_str!("episodes.rs")),
            ("hero.rs", include_str!("hero.rs")),
            ("season.rs", include_str!("season.rs")),
            ("cards.rs", include_str!("cards.rs")),
            ("cast.rs", include_str!("cast.rs")),
            ("about.rs", include_str!("about.rs")),
            ("trailer.rs", include_str!("trailer.rs")),
            ("extras.rs", include_str!("extras.rs")),
            ("related.rs", include_str!("related.rs")),
            ("collection.rs", include_str!("collection.rs")),
            ("failed.rs", include_str!("failed.rs")),
        ];
        for (name, text) in files {
            for (n, line) in text.lines().enumerate() {
                let code = line.split("//").next().unwrap_or("");
                assert!(!code.contains("H::metadata(") && !code.contains("MetadataLike>::metadata("),
                    "detail/{name}:{} reads the metadata view directly; go through `Page`", n + 1);
            }
        }
    }
}
