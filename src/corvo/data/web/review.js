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

  function scheduler(settings) {
    return FSRS.fsrs(FSRS.generatorParameters(settings.fsrs));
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

  // The card after grading it 1 (Again) .. 4 (Easy) at `now` (ms).
  function review(f, card, grade, now) {
    const next = f.next(toTs(card, now), new Date(now), grade).card;
    return fromTs(next, card && card.first_review != null ? card.first_review : now);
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
    let due = 0, learning = 0, newToday = 0, waiting = 0;
    for (const c of deck.cards) {
      const s = c.state;
      if (s && s.first_review >= start) newToday++;
      if (c.retired) continue;
      if (!s) { waiting++; continue; }
      if (isDue(s, now, end)) {
        if (s.state === REVIEW) due++; else learning++;
      }
    }
    const fresh = Math.max(0, Math.min(waiting, newLimit(deck) - newToday));
    return { due, learning, fresh, total: due + learning + fresh };
  }

  // new_per_day <= 0 means no daily limit on new cards.
  function newLimit(deck) {
    const n = deck.settings.new_per_day;
    return n > 0 ? n : Infinity;
  }

  // The next card to show, or null when the session is done. Order: learning steps that
  // are due, then review cards due today (oldest first), then new cards in lesson order
  // (a new card waits a day if its sibling was already reviewed today), then learning
  // steps due within 20 minutes. Retired cards never come.
  function next(deck, now, skip) {
    const [start, end] = dayBounds(now, deck.settings.day_starts_at);
    let learning = null, review = null, ahead = null, newToday = 0;
    const touched = new Set();
    for (const c of deck.cards) {
      const s = c.state;
      if (!s) continue;
      if (s.first_review >= start) newToday++;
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
    if (newToday < newLimit(deck)) {
      for (const c of deck.cards) {
        if (!c.state && !c.retired && c.id !== skip && !touched.has(c.note)) return c;
      }
    }
    return ahead;
  }

  // The cards a session will most likely show next, for prefetching their audio: what's
  // due (learning steps due within 20 minutes, review cards due today; soonest first),
  // then new cards in lesson order up to today's new-card limit. At most `n`.
  function upcoming(deck, now, n) {
    const [start, end] = dayBounds(now, deck.settings.day_starts_at);
    const due = [], fresh = [];
    let newToday = 0;
    for (const c of deck.cards) {
      const s = c.state;
      if (s && s.first_review >= start) newToday++;
      if (c.retired) continue;
      if (!s) { fresh.push(c); continue; }
      if (s.state === REVIEW ? s.due < end : s.state !== NEW && s.due <= now + LEARN_AHEAD) {
        due.push(c);
      }
    }
    due.sort((a, b) => a.state.due - b.state.due);
    const room = Math.max(0, Math.min(fresh.length, newLimit(deck) - newToday));
    return due.concat(fresh.slice(0, room)).slice(0, n);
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
      c.state = review(f, c.state, r.grade, r.at);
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
    scheduler, review, preview, label, dayBounds, isDue, counts, next, upcoming, toTs, fromTs,
    catchUp, unseen,
  };
});
