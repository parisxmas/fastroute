//! The board item storage: Java `UndoableObjects` (the item list, a `ConcurrentSkipListMap`
//! ordered by `Item.compareTo`, i.e. by **descending id**) plus the arena owning the items and
//! indexes the Java code computes by scanning the list.
//!
//! * Items live in a generational arena ([`ItemKey`]). Removing an item from the list keeps it
//!   readable as a tombstone until [`ItemRepository::compact`] (Java code keeps using removed
//!   items, e.g. the split pieces in `PolylineTrace.split`).
//! * [`ItemListCursor`] reproduces the weakly consistent `ConcurrentSkipListMap` iterator used
//!   through `startReadObject`/`readObject`: the next entry is prefetched when the previous one
//!   is returned, so an item removed after it was prefetched is still returned once; items
//!   inserted during the iteration have larger ids and are never visited.
//! * The undo levels of `UndoableObjects` are not ported (the board is snapshotted by cloning).
//! * Indexes: id -> key, net -> items of the net, component -> items of the component. They
//!   contain exactly the items of the list and iterate in list order (descending id).

use std::cmp::Reverse;
use std::collections::{BTreeMap, HashMap};
use std::ops::Bound;

use crate::datastructures::cow_vec::CowVec;
use crate::ids::{ComponentNo, ItemId, NetNo};

use super::item::{Item, ItemKey};

#[derive(Clone, Debug)]
struct Slot {
    generation: u32,
    item: Option<Item>,
    /// Content version of the item (see [`ItemRepository::version`]).
    version: u64,
}

/// Ordered map `descending id -> key` (Java `TreeSet<Item>` / the item list order).
pub type IdOrderedMap = BTreeMap<Reverse<i32>, ItemKey>;

/// Java `TreeSet<Item>`: a set of items ordered by descending id. Adding an item whose id is
/// already contained keeps the old entry (Java `TreeSet.add` returns false).
///
/// Representation: a sorted `Vec` (descending id) rather than a `BTreeMap`. These sets are
/// built transiently all over the routing loops (pick/contact/connection sets are usually
/// small), where a BTree node allocation per ~11 inserts dominated; a sorted vec inserts by
/// binary search + `memmove`, iterates as a slice, and clones by `memcpy`. Iteration order
/// (descending id) and duplicate handling are unchanged.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ItemSet {
    /// `(id, key)` pairs sorted by descending id, unique by id.
    entries: Vec<(i32, ItemKey)>,
}

impl ItemSet {
    pub fn new() -> Self {
        ItemSet { entries: Vec::new() }
    }

    /// Position of `id` in the descending-id order: `Ok(i)` if present, `Err(i)` = insertion point.
    #[inline]
    fn position(&self, id: i32) -> Result<usize, usize> {
        self.entries.binary_search_by(|&(eid, _)| eid.cmp(&id).reverse())
    }

    /// Java `add`: true if the set did not contain an item with this id.
    pub fn insert(&mut self, id: ItemId, key: ItemKey) -> bool {
        match self.position(id.0) {
            Ok(_) => false,
            Err(i) => {
                self.entries.insert(i, (id.0, key));
                true
            }
        }
    }

    /// Java `contains` (compares by id).
    pub fn contains(&self, id: ItemId) -> bool {
        self.position(id.0).is_ok()
    }

    /// Java `remove` (by id).
    pub fn remove(&mut self, id: ItemId) -> bool {
        match self.position(id.0) {
            Ok(i) => {
                self.entries.remove(i);
                true
            }
            Err(_) => false,
        }
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// The keys in set order (descending id).
    pub fn iter(&self) -> impl DoubleEndedIterator<Item = ItemKey> + '_ {
        self.entries.iter().map(|&(_, k)| k)
    }

    /// `(id, key)` pairs in set order.
    pub fn entries(&self) -> impl DoubleEndedIterator<Item = (ItemId, ItemKey)> + '_ {
        self.entries.iter().map(|&(id, k)| (ItemId(id), k))
    }

    /// The ids in set order.
    pub fn ids(&self) -> impl DoubleEndedIterator<Item = ItemId> + '_ {
        self.entries.iter().map(|&(id, _)| ItemId(id))
    }

    /// The first element (largest id).
    pub fn first(&self) -> Option<ItemKey> {
        self.entries.first().map(|&(_, k)| k)
    }

    /// Java `addAll`: merges `other` in (both sides are sorted by descending id, so this is a
    /// linear merge; on a duplicate id the existing entry is kept, like repeated `insert`).
    pub fn extend_from(&mut self, other: &ItemSet) {
        if other.is_empty() {
            return;
        }
        if self.is_empty() {
            self.entries.clone_from(&other.entries);
            return;
        }
        let mut merged: Vec<(i32, ItemKey)> = Vec::with_capacity(self.entries.len() + other.entries.len());
        let (mut i, mut j) = (0, 0);
        while i < self.entries.len() && j < other.entries.len() {
            let (eid, o) = (self.entries[i].0, other.entries[j].0);
            if eid > o {
                merged.push(self.entries[i]);
                i += 1;
            } else if eid < o {
                merged.push(other.entries[j]);
                j += 1;
            } else {
                merged.push(self.entries[i]);
                i += 1;
                j += 1;
            }
        }
        merged.extend_from_slice(&self.entries[i..]);
        merged.extend_from_slice(&other.entries[j..]);
        self.entries = merged;
    }

    /// Java `removeAll`.
    pub fn remove_all(&mut self, other: &ItemSet) {
        if other.is_empty() {
            return;
        }
        self.entries.retain(|&(id, _)| other.position(id).is_err());
    }

    /// Java `Collections.disjoint`.
    pub fn is_disjoint(&self, other: &ItemSet) -> bool {
        // both sorted descending: linear two-pointer scan
        let (mut i, mut j) = (0, 0);
        while i < self.entries.len() && j < other.entries.len() {
            let (a, b) = (self.entries[i].0, other.entries[j].0);
            if a == b {
                return false;
            } else if a > b {
                i += 1;
            } else {
                j += 1;
            }
        }
        true
    }

    /// Removes the elements for which `f` returns false.
    pub fn retain(&mut self, mut f: impl FnMut(ItemKey) -> bool) {
        self.entries.retain(|&(_, k)| f(k));
    }
}

/// Cursor over the item list with `ConcurrentSkipListMap` iterator semantics (see module docs).
#[derive(Clone, Debug)]
pub struct ItemListCursor {
    next: Option<(i32, ItemKey)>,
}

/// Arena + item list + indexes (Java `UndoableObjects` + `BoardItemRepository` scans).
#[derive(Clone, Debug, Default)]
pub struct ItemRepository {
    slots: CowVec<Slot>,
    free: Vec<u32>,
    list: IdOrderedMap,
    by_id: HashMap<i32, ItemKey>,
    by_net: HashMap<NetNo, IdOrderedMap>,
    by_component: HashMap<ComponentNo, IdOrderedMap>,
    /// Content epoch (see [`super::epoch`]): renewed by every `&mut` method.
    epoch: u64,
    /// Epoch of the board data outside the items that item properties depend on (components,
    /// library, rules), renewed by [`Self::touch_global`].
    global_epoch: u64,
}

impl ItemRepository {
    pub fn new() -> Self {
        Self::default()
    }

    /// The content epoch (see [`super::epoch`]).
    #[inline]
    pub fn epoch(&self) -> u64 {
        self.epoch
    }

    /// The epoch of the board data outside the items (see [`Self::touch_global`]).
    #[inline]
    pub fn global_epoch(&self) -> u64 {
        self.global_epoch
    }

    /// Called on mutable access to the components, library or rules.
    pub(crate) fn touch_global(&mut self) {
        self.touch();
        self.global_epoch = self.epoch;
    }

    #[inline]
    pub(crate) fn touch(&mut self) {
        self.epoch = super::epoch::next_epoch();
    }

    /// Adds an item to the arena (not to the list) and returns its key.
    pub fn alloc(&mut self, item: Item) -> ItemKey {
        self.touch();
        let version = self.epoch;
        if let Some(index) = self.free.pop() {
            let slot = &mut self.slots[index as usize];
            slot.item = Some(item);
            slot.version = version;
            ItemKey { index, generation: slot.generation }
        } else {
            let index = self.slots.len() as u32;
            self.slots.push(Slot { generation: 0, item: Some(item), version });
            ItemKey { index, generation: 0 }
        }
    }

    /// Content version of an item: a process-wide unique number (see [`super::epoch`]) renewed
    /// by every `&mut` access to the item and by changes of its search tree entries, so equal
    /// versions of a key denote equal item content (also across board clones).
    #[inline]
    pub fn version(&self, key: ItemKey) -> u64 {
        self.slots[key.index as usize].version
    }

    /// Renews the version of an item (its search tree entries changed).
    pub(crate) fn touch_item(&mut self, key: ItemKey) {
        self.touch();
        let epoch = self.epoch;
        if let Some(slot) = self.slots.get_mut(key.index as usize) {
            if slot.generation == key.generation {
                slot.version = epoch;
            }
        }
    }

    /// Read access to an item (also to removed items that were not yet compacted).
    #[inline]
    pub fn get(&self, key: ItemKey) -> &Item {
        self.try_get(key).expect("ItemRepository: stale item key")
    }

    #[inline]
    pub fn try_get(&self, key: ItemKey) -> Option<&Item> {
        let slot = self.slots.get(key.index as usize)?;
        if slot.generation != key.generation {
            return None;
        }
        slot.item.as_ref()
    }

    /// Mutable access. Do not change the id or the nets of a listed item through this (use
    /// [`Self::set_nets`]), the indexes would get inconsistent.
    #[inline]
    pub(crate) fn get_mut(&mut self, key: ItemKey) -> &mut Item {
        self.touch();
        let epoch = self.epoch;
        let slot = &mut self.slots[key.index as usize];
        assert!(slot.generation == key.generation, "ItemRepository: stale item key");
        slot.version = epoch;
        slot.item.as_mut().expect("ItemRepository: freed item")
    }

    /// Number of arena slots (upper bound of `ItemKey::index`).
    pub fn slot_count(&self) -> usize {
        self.slots.len()
    }

    // ------------------------------------------------------------------------------------------
    // list

    /// Java `UndoableObjects.insert`: puts the item into the list (replacing an entry with the
    /// same id, like `ConcurrentSkipListMap.put`).
    pub fn list_insert(&mut self, key: ItemKey) {
        self.touch();
        let (id, nets, component) = {
            let item = self.get(key);
            (item.id().0, item.net_numbers().to_vec(), item.component_no())
        };
        if let Some(old) = self.list.insert(Reverse(id), key) {
            if old != key {
                self.unindex(old, id);
            }
        }
        self.by_id.insert(id, key);
        for n in nets {
            if n > 0 {
                self.by_net.entry(n).or_default().insert(Reverse(id), key);
            }
        }
        self.by_component.entry(component).or_default().insert(Reverse(id), key);
    }

    fn unindex(&mut self, key: ItemKey, id: i32) {
        self.touch();
        let (nets, component) = {
            let item = self.get(key);
            (item.net_numbers().to_vec(), item.component_no())
        };
        for n in nets {
            if let Some(m) = self.by_net.get_mut(&n) {
                if m.get(&Reverse(id)) == Some(&key) {
                    m.remove(&Reverse(id));
                }
            }
        }
        if let Some(m) = self.by_component.get_mut(&component) {
            if m.get(&Reverse(id)) == Some(&key) {
                m.remove(&Reverse(id));
            }
        }
    }

    /// Java `UndoableObjects.delete`: removes the entry with the item's id from the list.
    /// Returns false if no such entry exists.
    pub fn list_remove(&mut self, key: ItemKey) -> bool {
        self.touch();
        let id = self.get(key).id().0;
        let Some(listed) = self.list.remove(&Reverse(id)) else {
            return false;
        };
        self.unindex(listed, id);
        if self.by_id.get(&id) == Some(&listed) {
            self.by_id.remove(&id);
        }
        true
    }

    /// True if the item (this key) is in the list.
    pub fn is_listed(&self, key: ItemKey) -> bool {
        match self.try_get(key) {
            Some(item) => self.list.get(&Reverse(item.id().0)) == Some(&key),
            None => false,
        }
    }

    /// Changes the nets of an item, keeping the indexes consistent.
    pub(crate) fn set_nets(&mut self, key: ItemKey, nets: Vec<NetNo>) {
        self.touch();
        let listed = self.is_listed(key);
        let id = self.get(key).id().0;
        if listed {
            self.unindex(key, id);
        }
        self.get_mut(key).net_numbers = nets;
        if listed {
            self.list_insert(key);
        }
    }

    /// Changes the component of an item, keeping the indexes consistent.
    pub(crate) fn set_component(&mut self, key: ItemKey, component: ComponentNo) {
        self.touch();
        let listed = self.is_listed(key);
        let id = self.get(key).id().0;
        if listed {
            self.unindex(key, id);
        }
        self.get_mut(key).component_no = component;
        if listed {
            self.list_insert(key);
        }
    }

    /// Number of listed items.
    pub fn len(&self) -> usize {
        self.list.len()
    }

    pub fn is_empty(&self) -> bool {
        self.list.is_empty()
    }

    /// The listed items in list order (Java `getItems()`, a snapshot).
    pub fn keys(&self) -> Vec<ItemKey> {
        self.list.values().copied().collect()
    }

    /// Iterator over the listed items in list order (no concurrent modification possible).
    pub fn iter(&self) -> impl DoubleEndedIterator<Item = ItemKey> + '_ {
        self.list.values().copied()
    }

    /// Java `getItem(id)` restricted to listed items.
    pub fn by_id(&self, id: ItemId) -> Option<ItemKey> {
        self.by_id.get(&id.0).copied()
    }

    /// The listed items containing net `net` (list order).
    pub fn net_items(&self, net: NetNo) -> impl DoubleEndedIterator<Item = ItemKey> + '_ {
        self.by_net.get(&net).into_iter().flat_map(|m| m.values().copied())
    }

    /// The listed items of a component (list order).
    pub fn component_items(&self, component: ComponentNo) -> impl DoubleEndedIterator<Item = ItemKey> + '_ {
        self.by_component.get(&component).into_iter().flat_map(|m| m.values().copied())
    }

    /// Java `startReadObject()`: a cursor prefetching the first entry.
    pub fn cursor(&self) -> ItemListCursor {
        ItemListCursor { next: self.list.iter().next().map(|(r, k)| (r.0, *k)) }
    }

    /// Java `readObject(it)`: returns the prefetched entry and prefetches its successor in the
    /// current list.
    pub fn cursor_next(&self, cursor: &mut ItemListCursor) -> Option<ItemKey> {
        let (id, key) = cursor.next.take()?;
        cursor.next = self
            .list
            .range((Bound::Excluded(Reverse(id)), Bound::Unbounded))
            .next()
            .map(|(r, k)| (r.0, *k));
        Some(key)
    }

    // ------------------------------------------------------------------------------------------
    // compaction

    /// Frees all arena slots of items that are neither listed nor on the board. Keys of freed
    /// items become stale (and their slots are reused). Call only at a point where no removed
    /// item is referenced any more.
    pub fn compact(&mut self) -> Vec<ItemKey> {
        self.touch();
        let mut freed = Vec::new();
        for (index, slot) in self.slots.iter_mut().enumerate() {
            let Some(item) = &slot.item else { continue };
            let key = ItemKey { index: index as u32, generation: slot.generation };
            let listed = self.list.get(&Reverse(item.id().0)) == Some(&key);
            if !listed && !item.is_on_board() {
                slot.item = None;
                slot.generation = slot.generation.wrapping_add(1);
                self.free.push(index as u32);
                freed.push(key);
            }
        }
        freed
    }
}
