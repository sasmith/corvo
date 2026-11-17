// Flashcard scheduling for the lesson page: ts-fsrs plus the day and queue rules.
// Loaded by index.html after ts-fsrs.js (global FSRS), and by tests/test_srs.py in Node.
// The server (srs.py, reviews.py) applies the same rules to the review log, so a card's
// state here and there agree; see srs.py for why that needs care.
(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(require("./ts-fsrs.js"));
  } else {
    root.Review = factory(root.FSRS);
  }
})(typeof self !== "undefined" ? self : this, function (FSRS) {
  "use strict";
  const NEW = 0, LEARNING = 1, REVIEW = 2, RELEARNING = 3;
  const MINUTE = 60000, DAY = 86400000;
  const LEARN_AHEAD = 20 * MINUTE;  // as in Anki: finish learning steps due soon

  // A ts-fsrs scheduler for the deck's settings. With focus "speaking", recognition and
  // listening cards have their own (fsrs_receptive: graduate sooner, longer intervals),
  // as f.receptive; forCard picks a card's (reviews.py CourseScheduler does the same).
  function scheduler(settings) {
    const f = FSRS.fsrs(FSRS.generatorParameters(settings.fsrs));
    if (settings.fsrs_receptive) f.receptive = FSRS.fsrs(FSRS.generatorParameters(settings.fsrs_receptive));
    return f;
  }

  // Template 0 (word recognition, sentence listening) is receptive; 1 is production.
  function isReceptive(c) {
    const ord = c.ord != null ? c.ord : Number(String(c.id).split("/").pop());
    return ord === 0;
  }

  function forCard(f, c) {
    return f.receptive && c && isReceptive(c) ? f.receptive : f;
  }

  // "Retire this? You know it": a card rated Easy the last few times in a row, or with
  // a very long stability (reviews.suggest_retire). Only ever offered, never done.
  function suggestRetire(settings, state) {
    const t = settings && settings.retire_suggest;
    if (!t || !state || state.state !== REVIEW) return false;
    return (state.easy_run || 0) >= t.easy_run || (state.stability || 0) >= t.stability;
  }

  // Card state is plain JSON with epoch-ms times (srs.py documents the shape).
  function toTs(card, now) {
    if (!card) return FSRS.createEmptyCard(new Date(now));
    return {
      due: new Date(card.due),
      stability: card.stability,
      difficulty: card.difficulty,
      elapsed_days: card.elapsed_days || 0,
      scheduled_days: card.scheduled_days || 0,
      learning_steps: card.step || 0,
      reps: card.reps,
      lapses: card.lapses,
      state: card.state,
      last_review: card.last_review == null ? undefined : new Date(card.last_review),
    };
  }

  function fromTs(c, firstReview) {
    const out = {
      state: c.state,
      step: c.learning_steps || 0,
      stability: c.stability,
      difficulty: c.difficulty,
      due: c.due.getTime(),
      last_review: c.last_review ? c.last_review.getTime() : null,
      reps: c.reps,
      lapses: c.lapses,
      scheduled_days: c.scheduled_days,
      elapsed_days: c.elapsed_days,
    };
    if (firstReview != null) out.first_review = firstReview;
    return out;
  }

  // The card after grading it 1 (Again) .. 4 (Easy) at `now` (ms). Like the server's
  // replay, it keeps first_review and easy_run (Easy grades in a row) beside the state.
  function review(f, card, grade, now) {
    const next = f.next(toTs(card, now), new Date(now), grade).card;
    const out = fromTs(next, card && card.first_review != null ? card.first_review : now);
    out.easy_run = grade === 4 ? ((card && card.easy_run) || 0) + 1 : 0;
    return out;
  }

  // What each grade would do, for the buttons' interval labels: {1: ms until due, ...}.
  function preview(f, card, now) {
    const all = f.repeat(toTs(card, now), new Date(now));
    const out = {};
    for (const g of [1, 2, 3, 4]) out[g] = all[g].card.due.getTime() - now;
    return out;
  }

  function label(ms) {
    const m = ms / MINUTE;
    if (m < 60) return Math.max(1, Math.round(m)) + "m";
    if (m < 1440) return Math.round(m / 60) + "h";
    const d = ms / DAY;
    if (d < 30) return Math.round(d) + "d";
    if (d < 365) return Math.round(d / 30) + "mo";
    return (d / 365).toFixed(1).replace(/\.0$/, "") + "y";
  }

  // [start, end) of the review day containing `now`, in this device's local time;
  // days begin at `startsAt` o'clock, as in Anki.
  function dayBounds(now, startsAt) {
    const start = new Date(now);
    start.setHours(startsAt, 0, 0, 0);
    if (start.getTime() > now) start.setDate(start.getDate() - 1);
    const end = new Date(start);
    end.setDate(end.getDate() + 1);
    end.setHours(startsAt, 0, 0, 0);
    return [start.getTime(), end.getTime()];
  }

  // Review cards are due all day on their day; learning steps when their minute comes.
  function isDue(state, now, dayEnd) {
    if (!state || state.state === NEW) return false;
    if (state.state === REVIEW) return state.due < dayEnd;
    return state.due <= now;
  }

  // Counts for "Review (N due)" and the session header. Retired cards (a word or
  // sentence the learner said they don't need: reviews.py) don't count, except that
  // one first reviewed today still used up a new card.
  function counts(deck, now) {
    const [start, end] = dayBounds(now, deck.settings.day_starts_at);
    let due = 0, learning = 0;
    for (const c of deck.cards) {
      const s = c.state;
      if (c.retired || !s) continue;
      if (isDue(s, now, end)) {
        if (s.state === REVIEW) due++; else learning++;
      }
    }
    const b = newBudget(deck, start);
    const fresh = b.speaking
      ? Math.min(b.pWait, b.pRoom) + Math.min(b.rWait, b.rRoom)
      : Math.max(0, Math.min(b.pWait + b.rWait, b.room));
    return { due, learning, fresh, total: due + learning + fresh };
  }

  // new_per_day <= 0 means no daily limit on new cards.
  function newLimit(deck) {
    const n = deck.settings.new_per_day;
    return n > 0 ? n : Infinity;
  }

  // Today's room for new cards. With focus "speaking", production cards (saying the
  // sentence, giving the word) take most of it: recognition/listening cards get at most
  // receptive_share of the day's limit while production cards are waiting, and all of
  // it when none are (reviews.py orders the deck the same way). {speaking, room: left
  // today, pRoom/rRoom: left for production/receptive cards, pWait/rWait: waiting}.
  function newBudget(deck, start) {
    const limit = newLimit(deck);
    let today = 0, pToday = 0, rToday = 0, pWait = 0, rWait = 0;
    for (const c of deck.cards) {
      const s = c.state, rec = isReceptive(c);
      if (s && s.first_review >= start) { today++; if (rec) rToday++; else pToday++; }
      if (!s && !c.retired) { if (rec) rWait++; else pWait++; }
    }
    const room = Math.max(0, limit - today);
    const speaking = deck.settings.focus === "speaking" && limit !== Infinity;
    if (!speaking) return { speaking, room, pRoom: room, rRoom: room, pWait, rWait };
    const share = deck.settings.receptive_share != null ? deck.settings.receptive_share : 0.25;
    const rAvail = rToday + rWait, pAvail = pToday + pWait;
    const pCap = rAvail > 0 ? limit - Math.min(Math.ceil(limit * share), rAvail) : limit;
    const pTarget = Math.min(pAvail, pCap);
    const rTarget = Math.min(rAvail, limit - pTarget);
    return {
      speaking, room, pWait, rWait,
      pRoom: Math.max(0, Math.min(room, pTarget - pToday)),
      rRoom: Math.max(0, Math.min(room, rTarget - rToday)),
    };
  }

  // The next card to show, or null when the session is done. Order: learning steps that
  // are due, then review cards due today (oldest first), then new cards in lesson order
  // (with focus "speaking", production cards before recognition/listening ones, within
  // newBudget; a new card waits a day if its sibling was already reviewed today), then
  // learning steps due within 20 minutes. Retired cards never come.
  function next(deck, now, skip) {
    const [start, end] = dayBounds(now, deck.settings.day_starts_at);
    let learning = null, review = null, ahead = null;
    const touched = new Set();
    for (const c of deck.cards) {
      const s = c.state;
      if (!s) continue;
      if (s.last_review >= start) touched.add(c.note);
      if (c.id === skip || c.retired) continue;
      if (s.state === LEARNING || s.state === RELEARNING) {
        if (s.due <= now) { if (!learning || s.due < learning.state.due) learning = c; }
        else if (s.due <= now + LEARN_AHEAD) { if (!ahead || s.due < ahead.state.due) ahead = c; }
      } else if (s.state === REVIEW && s.due < end) {
        if (!review || s.due < review.state.due) review = c;
      }
    }
    if (learning) return learning;
    if (review) return review;
    const b = newBudget(deck, start);
    const ok = (c) => !c.state && !c.retired && c.id !== skip && !touched.has(c.note);
    if (b.speaking) {
      if (b.pRoom > 0) for (const c of deck.cards) if (!isReceptive(c) && ok(c)) return c;
      if (b.rRoom > 0) for (const c of deck.cards) if (isReceptive(c) && ok(c)) return c;
    } else if (b.room > 0) {
      for (const c of deck.cards) if (ok(c)) return c;
    }
    return ahead;
  }

  // The cards a session will most likely show next, for prefetching their audio: what's
  // due (learning steps due within 20 minutes, review cards due today; soonest first),
  // then new cards in the order next() takes them, up to today's new-card room. At most `n`.
  function upcoming(deck, now, n) {
    const [start, end] = dayBounds(now, deck.settings.day_starts_at);
    const due = [], prod = [], rec = [];
    for (const c of deck.cards) {
      const s = c.state;
      if (c.retired) continue;
      if (!s) { (isReceptive(c) ? rec : prod).push(c); continue; }
      if (s.state === REVIEW ? s.due < end : s.state !== NEW && s.due <= now + LEARN_AHEAD) {
        due.push(c);
      }
    }
    due.sort((a, b) => a.state.due - b.state.due);
    const b = newBudget(deck, start);
    const fresh = b.speaking
      ? prod.slice(0, b.pRoom).concat(rec.slice(0, b.rRoom))
      : deck.cards.filter((c) => !c.state && !c.retired).slice(0, b.room);
    return due.concat(fresh).slice(0, n);
  }

  // Bring a deck's card states up to date with this device's own reviews, in time
  // order: ones not sent yet, and ones the server has confirmed but that a deck fetched
  // (or saved) before they reached it lacks. Without the confirmed ones, a deck fetched
  // during a session and used when it ends brings the session's cards back as due.
  // A review already in a card's state (last_review >= at) is skipped, so applying one
  // twice is harmless. `cardIds` (a Set) limits it to those cards. Changes `deck`.
  //
  // Undo entries ({undo: <review id>, card, undone_at, before}, made by the page's Undo)
  // take a grade back: the review undone is left out, and a card whose state still ends
  // with it (last_review == undone_at: the server had it, but not the undo yet) goes
  // back to `before`, its state before that grade.
  //
  // Retire lines ({card, retire: true|false, at}) retire a card's note, all its cards, or
  // bring it back; a card whose `retired_at` is that late already has it. An undo of
  // one carries `was` ({retired, retired_at} before it) and puts that back on cards that
  // still show the retire line undone (retired_at == undone_at).
  function catchUp(f, deck, reviews, cardIds) {
    const byId = new Map(deck.cards.map((c) => [c.id, c]));
    const siblings = (id) => {
      const c = byId.get(id);
      return c ? deck.cards.filter((x) => x.note === c.note) : [];
    };
    const undone = new Set();
    for (const u of reviews) {
      if (u.undo == null) continue;
      undone.add(u.undo);
      const c = byId.get(u.card);
      if (!c || (cardIds && !cardIds.has(u.card))) continue;
      if (u.was) {
        for (const x of siblings(u.card)) {
          if (x.retired_at === u.undone_at) {
            x.retired = !!u.was.retired; x.retired_at = u.was.retired_at == null ? null : u.was.retired_at;
          }
        }
      } else if (c.state && c.state.last_review === u.undone_at) {
        c.state = u.before ? JSON.parse(JSON.stringify(u.before)) : null;
      }
    }
    for (const r of [...reviews].sort((a, b) => a.at - b.at)) {
      if (r.undo != null || undone.has(r.id)) continue;
      const c = byId.get(r.card);
      if (!c || (cardIds && !cardIds.has(r.card))) continue;
      if (r.retire != null) {
        for (const x of siblings(r.card)) {
          if (x.retired_at != null && x.retired_at >= r.at) continue;
          x.retired = !!r.retire; x.retired_at = r.at;
        }
        continue;
      }
      if (c.state && c.state.last_review >= r.at) continue;
      c.state = review(forCard(f, c), c.state, r.grade, r.at);
    }
    return deck;
  }

  // The confirmed reviews worth keeping for catchUp: ones a deck from the server
  // doesn't have yet (pass `deck` = null to skip that check), from the last two days.
  const KEEP_SENT = 2 * DAY;
  function unseen(deck, reviews, now) {
    const byId = deck ? new Map(deck.cards.map((c) => [c.id, c])) : null;
    return reviews.filter((r) => {
      if (r.at < now - KEEP_SENT) return false;
      const c = byId && byId.get(r.card);
      if (r.retire != null) return !(c && c.retired_at != null && c.retired_at >= r.at);
      return !(c && c.state && c.state.last_review >= r.at);
    });
  }

  return {
    NEW, LEARNING, REVIEW, RELEARNING,
    scheduler, forCard, isReceptive, suggestRetire, review, preview, label, dayBounds, isDue,
    counts, next, upcoming, newBudget, toTs, fromTs,
    catchUp, unseen,
  };
});
