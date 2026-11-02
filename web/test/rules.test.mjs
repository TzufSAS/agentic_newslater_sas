// Tests for web/firestore.rules on the Firestore emulator. Run from web/:
//   npm run test:rules
// (firebase emulators:exec starts the emulator for project demo-sas-digest: a demo- project is
// offline and never touches a real one; it needs Java 21). The company domain, the allowed topic ids
// and the source filter ids are read from web/site.yaml, the generated rules and topics.json, so the
// tests follow topics.yaml.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { after, before, beforeEach, describe, test } from 'node:test';

import { assertFails, assertSucceeds, initializeTestEnvironment } from '@firebase/rules-unit-testing';
import {
  Timestamp,
  collection,
  deleteDoc,
  deleteField,
  doc,
  getDoc,
  getDocs,
  query,
  serverTimestamp,
  setDoc,
  updateDoc,
  where,
} from 'firebase/firestore';

const WEB = new URL('../', import.meta.url);
const read = (path) => readFileSync(new URL(path, WEB), 'utf8');

const RULES = read('firestore.rules');
const DOMAIN = read('site.yaml').match(/^domain:\s*["']?([^\s"'#]+)/m)?.[1]?.toLowerCase();
const ruleIds = (name) => [
  ...(RULES.match(new RegExp(`function ${name}\\(\\)\\s*\\{\\s*return\\s*\\[([^\\]]*)\\]`))?.[1] ?? '').matchAll(/'([^']+)'/g),
].map((m) => m[1]);
const ALLOWED = ruleIds('allowedTopicIds');
const RULE_FILTERS = ruleIds('filterTopicIds');
const TOPICS = JSON.parse(read('public/topics.json'));
// Source filter groups (e.g. github): allowed, but never enough on their own.
const FILTER_IDS = TOPICS.groups.filter((g) => g.filter === true).map((g) => g.id);

const ALICE = 'alice-uid';
const BOB = 'bob-uid';
const ALICE_EMAIL = `alice@${DOMAIN}`;
const KEYS = ['email', 'topics', 'cadence', 'lang', 'created_at', 'active'];

// A group id (= the whole group) and a sub-topic id from another group.
const SUBJECTS = TOPICS.groups.filter((g) => g.filter !== true);
const GROUP_ID = SUBJECTS[0].id;
const TOPIC_ID = SUBJECTS[1].topics[0].id;

// Tokens that are not a verified company user (create, update).
const badTokens = {
  'another domain': { email: 'alice@example.com' },
  'look-alike: company domain followed by another': { email: `alice@${DOMAIN}.evil.com` },
  'look-alike: company domain as a suffix of another label': { email: `alice@not${DOMAIN}` },
  'a subdomain of the company domain': { email: `alice@mail.${DOMAIN}` },
  'the company domain in the local part': { email: `${DOMAIN}@example.com` },
  'an unverified company address': { email_verified: false },
  'no email_verified claim': { email_verified: undefined },
};

let env;

/** Firestore as a signed-in user; by default Alice with a verified company address. */
function userDb(uid = ALICE, token = {}) {
  return env.authenticatedContext(uid, { email: ALICE_EMAIL, email_verified: true, ...token }).firestore();
}

/** The document the page writes, with ``changes`` applied. */
function subscription(changes = {}) {
  return {
    email: ALICE_EMAIL,
    topics: [GROUP_ID, TOPIC_ID],
    cadence: 'weekly',
    lang: 'he',
    created_at: serverTimestamp(),
    active: true,
    ...changes,
  };
}

function without(key) {
  const data = subscription();
  delete data[key];
  return data;
}

const subscriberRef = (db, uid = ALICE) => doc(db, 'subscribers', uid);

/** Writes a subscriber document directly, bypassing the rules (as the admin console would). */
async function seed(uid, data = subscription()) {
  await env.withSecurityRulesDisabled(async (ctx) => {
    await setDoc(subscriberRef(ctx.firestore(), uid), data);
  });
}

describe('firestore.rules', () => {
  before(async () => {
    assert.ok(DOMAIN, 'web/site.yaml has no domain');
    assert.ok(ALLOWED.length > 0, 'no allowedTopicIds() list in web/firestore.rules');
    assert.match(RULES, /function filterTopicIds\(\)/, 'no filterTopicIds() list in web/firestore.rules');
    assert.deepEqual(RULE_FILTERS, [...FILTER_IDS].sort(), 'filterTopicIds() differs from the filter groups');
    for (const group of TOPICS.groups) {
      assert.ok(ALLOWED.includes(group.id), `group ${group.id} missing from the rules`);
      for (const topic of group.topics) {
        assert.ok(ALLOWED.includes(topic.id), `sub-topic ${topic.id} missing from the rules`);
      }
    }
    env = await initializeTestEnvironment({ projectId: 'demo-sas-digest', firestore: { rules: RULES } });
  });

  after(async () => {
    await env?.cleanup();
  });

  beforeEach(async () => {
    await env.clearFirestore();
  });

  describe('create', () => {
    test('a verified company user creates their own subscription', async () => {
      await assertSucceeds(setDoc(subscriberRef(userDb()), subscription()));
    });

    for (const cadence of ['daily', 'weekly', 'monthly']) {
      test(`cadence ${cadence} is allowed`, async () => {
        await assertSucceeds(setDoc(subscriberRef(userDb()), subscription({ cadence })));
      });
    }

    for (const lang of ['he', 'en']) {
      test(`lang ${lang} is allowed`, async () => {
        await assertSucceeds(setDoc(subscriberRef(userDb()), subscription({ lang })));
      });
    }

    test('an upper-case company address is allowed (the domain check ignores case)', async () => {
      const email = `Alice@${DOMAIN.toUpperCase()}`;
      await assertSucceeds(setDoc(subscriberRef(userDb(ALICE, { email })), subscription({ email })));
    });

    test('a single sub-topic is allowed', async () => {
      await assertSucceeds(setDoc(subscriberRef(userDb()), subscription({ topics: [TOPIC_ID] })));
    });

    test('every allowed id at once (up to 40) is allowed', async () => {
      await assertSucceeds(setDoc(subscriberRef(userDb()), subscription({ topics: ALLOWED.slice(0, 40) })));
    });

    for (const filterId of FILTER_IDS) {
      test(`the source filter ${filterId} next to a group is allowed`, async () => {
        await assertSucceeds(setDoc(subscriberRef(userDb()), subscription({ topics: [GROUP_ID, filterId] })));
      });

      test(`the source filter ${filterId} next to a sub-topic is allowed`, async () => {
        await assertSucceeds(setDoc(subscriberRef(userDb()), subscription({ topics: [filterId, TOPIC_ID] })));
      });

      test(`denied: the source filter ${filterId} alone`, async () => {
        await assertFails(setDoc(subscriberRef(userDb()), subscription({ topics: [filterId] })));
      });
    }

    test('denied: only source filters, all of them', async () => {
      if (!FILTER_IDS.length) return;
      await assertFails(setDoc(subscriberRef(userDb()), subscription({ topics: FILTER_IDS })));
    });

    // Identity: the document is otherwise valid (its email equals the token's).
    for (const [name, token] of Object.entries(badTokens)) {
      test(`denied: ${name}`, async () => {
        const email = token.email ?? ALICE_EMAIL;
        await assertFails(setDoc(subscriberRef(userDb(ALICE, token)), subscription({ email })));
      });
    }

    test('denied: no email in the token', async () => {
      const db = env.authenticatedContext(ALICE, {}).firestore();
      await assertFails(setDoc(subscriberRef(db), subscription()));
    });

    test('denied: unauthenticated', async () => {
      await assertFails(setDoc(subscriberRef(env.unauthenticatedContext().firestore()), subscription()));
    });

    test("denied: someone else's document (uid mismatch)", async () => {
      await assertFails(setDoc(subscriberRef(userDb(), BOB), subscription()));
    });

    const badDocs = {
      'email differs from the token': subscription({ email: `bob@${DOMAIN}` }),
      'email differs from the token only in case': subscription({ email: ALICE_EMAIL.toUpperCase() }),
      'an extra key': subscription({ profile_id: 'consultant' }),
      ...Object.fromEntries(KEYS.map((key) => [`missing key ${key}`, without(key)])),
      'unknown cadence': subscription({ cadence: 'hourly' }),
      'cadence with different case': subscription({ cadence: 'Weekly' }),
      'unknown lang': subscription({ lang: 'fr' }),
      'lang with different case': subscription({ lang: 'HE' }),
      'lang is not a string': subscription({ lang: 1 }),
      'no topics': subscription({ topics: [] }),
      '41 topics': subscription({ topics: Array.from({ length: 41 }, (_, i) => ALLOWED[i % ALLOWED.length]) }),
      'an unknown topic id': subscription({ topics: [GROUP_ID, 'not-a-topic'] }),
      'the non-subscribable group other': subscription({ topics: ['other'] }),
      'duplicate ids': subscription({ topics: [TOPIC_ID, TOPIC_ID] }),
      'topics is a string, not a list': subscription({ topics: TOPIC_ID }),
      'a topic that is not a string': subscription({ topics: [1] }),
      'created_at is a client timestamp': subscription({ created_at: Timestamp.now() }),
      'created_at is in the past': subscription({ created_at: Timestamp.fromDate(new Date('2020-01-01T00:00:00Z')) }),
      'active is false': subscription({ active: false }),
      'active is the string "true"': subscription({ active: 'true' }),
    };
    for (const [name, data] of Object.entries(badDocs)) {
      test(`denied: ${name}`, async () => {
        await assertFails(setDoc(subscriberRef(userDb()), data));
      });
    }

    test('denied: writing the document again (an update, not a create)', async () => {
      await assertSucceeds(setDoc(subscriberRef(userDb()), subscription()));
      await assertFails(setDoc(subscriberRef(userDb()), subscription({ cadence: 'daily' })));
    });
  });

  describe('read', () => {
    test('a user reads their own document after creating it', async () => {
      const db = userDb();
      await assertSucceeds(setDoc(subscriberRef(db), subscription()));
      const snap = await assertSucceeds(getDoc(subscriberRef(db)));
      assert.equal(snap.exists(), true);
      assert.deepEqual(snap.data().topics, [GROUP_ID, TOPIC_ID]);
      assert.equal(snap.data().email, ALICE_EMAIL);
    });

    test('a user may look up their own document before it exists', async () => {
      const snap = await assertSucceeds(getDoc(subscriberRef(userDb())));
      assert.equal(snap.exists(), false);
    });

    test("denied: someone else's document", async () => {
      await seed(BOB, subscription({ email: `bob@${DOMAIN}` }));
      await assertFails(getDoc(subscriberRef(userDb(), BOB)));
    });

    test('denied: own document with an unverified address', async () => {
      await seed(ALICE);
      await assertFails(getDoc(subscriberRef(userDb(ALICE, { email_verified: false }))));
    });

    test('denied: own document with another domain', async () => {
      await seed(ALICE);
      await assertFails(getDoc(subscriberRef(userDb(ALICE, { email: 'alice@example.com' }))));
    });

    test('denied: unauthenticated', async () => {
      await seed(ALICE);
      await assertFails(getDoc(subscriberRef(env.unauthenticatedContext().firestore())));
    });

    test('denied: listing the collection', async () => {
      await seed(ALICE);
      await assertFails(getDocs(collection(userDb(), 'subscribers')));
    });

    test('denied: a query for own email', async () => {
      await seed(ALICE);
      await assertFails(getDocs(query(collection(userDb(), 'subscribers'), where('email', '==', ALICE_EMAIL))));
    });
  });

  describe('update', () => {
    /** A change as the page writes it: ``changes`` plus the server's updated_at. */
    const change = (changes = {}) => ({ ...changes, updated_at: serverTimestamp() });
    const update = (changes, db = userDb()) => updateDoc(subscriberRef(db), changes);

    /** A document from before the language choice: no lang (it means English). */
    const legacy = (changes = {}) => ({ ...without('lang'), ...changes });

    test('the edit: topics, cadence and lang together; email and created_at stay', async () => {
      await seed(ALICE);
      await assertSucceeds(update(change({ topics: [TOPIC_ID], cadence: 'daily', lang: 'en' })));
      const snap = await getDoc(subscriberRef(userDb()));
      assert.deepEqual(snap.data().topics, [TOPIC_ID]);
      assert.equal(snap.data().cadence, 'daily');
      assert.equal(snap.data().lang, 'en');
      assert.equal(snap.data().email, ALICE_EMAIL);
      assert.ok(snap.data().created_at);
      assert.ok(snap.data().updated_at);
    });

    for (const cadence of ['daily', 'weekly', 'monthly']) {
      test(`cadence ${cadence} is allowed`, async () => {
        await seed(ALICE);
        await assertSucceeds(update(change({ cadence })));
      });
    }

    for (const lang of ['he', 'en']) {
      test(`lang ${lang} is allowed`, async () => {
        await seed(ALICE);
        await assertSucceeds(update(change({ lang })));
      });
    }

    test('a save that changes nothing but updated_at is allowed', async () => {
      await seed(ALICE);
      await assertSucceeds(update(change({ topics: [GROUP_ID, TOPIC_ID], cadence: 'weekly', lang: 'he' })));
    });

    test('every allowed id at once (up to 40) is allowed', async () => {
      await seed(ALICE);
      await assertSucceeds(update(change({ topics: ALLOWED.slice(0, 40) })));
    });

    for (const filterId of FILTER_IDS) {
      test(`the source filter ${filterId} next to a sub-topic is allowed`, async () => {
        await seed(ALICE);
        await assertSucceeds(update(change({ topics: [filterId, TOPIC_ID] })));
      });
    }

    test('cancel: active false; the choices stay', async () => {
      await seed(ALICE);
      await assertSucceeds(update(change({ active: false })));
      const snap = await getDoc(subscriberRef(userDb()));
      assert.equal(snap.data().active, false);
      assert.deepEqual(snap.data().topics, [GROUP_ID, TOPIC_ID]);
    });

    test('resubscribe: active true again', async () => {
      await seed(ALICE, subscription({ active: false }));
      await assertSucceeds(update(change({ active: true })));
    });

    test('an edit of a cancelled document is allowed', async () => {
      await seed(ALICE, subscription({ active: false }));
      await assertSucceeds(update(change({ cadence: 'daily' })));
    });

    test('cancel and resubscribe a document without lang', async () => {
      await seed(ALICE, legacy());
      await assertSucceeds(update(change({ active: false })));
      await assertSucceeds(update(change({ active: true })));
    });

    test('the edit of a document without lang adds one', async () => {
      await seed(ALICE, legacy());
      await assertSucceeds(update(change({ cadence: 'daily', lang: 'he' })));
    });

    test('cancel is allowed even when the admin left choices the page would not write', async () => {
      await seed(ALICE, subscription({ topics: ['no-such-topic'], cadence: 'hourly' }));
      await assertSucceeds(update(change({ active: false })));
    });

    test('denied: resubscribe while the choices are invalid', async () => {
      await seed(ALICE, subscription({ topics: ['no-such-topic'], active: false }));
      await assertFails(update(change({ active: true })));
    });

    test('an admin-added field (profile_id) is kept through an edit and a cancel', async () => {
      await seed(ALICE, subscription({ profile_id: 'alice' }));
      await assertSucceeds(update(change({ topics: [TOPIC_ID] })));
      await assertSucceeds(update(change({ active: false })));
      const snap = await getDoc(subscriberRef(userDb()));
      assert.equal(snap.data().profile_id, 'alice');
    });

    test('an update after an earlier one (updated_at already set) is allowed', async () => {
      await seed(ALICE);
      await assertSucceeds(update(change({ active: false })));
      await assertSucceeds(update(change({ active: true })));
    });

    test('denied: no updated_at', async () => {
      await seed(ALICE);
      await assertFails(update({ cadence: 'daily' }));
    });

    test('denied: no updated_at on a cancel', async () => {
      await seed(ALICE);
      await assertFails(update({ active: false }));
    });

    // Each is otherwise a valid change: updated_at is the server's timestamp unless named.
    const badChanges = {
      'updated_at is a client timestamp': { cadence: 'daily', updated_at: Timestamp.now() },
      'updated_at is in the past': {
        cadence: 'daily',
        updated_at: Timestamp.fromDate(new Date('2020-01-01T00:00:00Z')),
      },
      'changing email': change({ email: `bob@${DOMAIN}` }),
      'changing email only in case': change({ email: ALICE_EMAIL.toUpperCase() }),
      'changing created_at': change({ created_at: serverTimestamp() }),
      'removing created_at': change({ created_at: deleteField() }),
      'adding profile_id': change({ profile_id: 'alice' }),
      'adding an unknown field': change({ note: 'hello' }),
      'removing lang': change({ lang: deleteField() }),
      'removing topics': change({ topics: deleteField() }),
      'removing cadence': change({ cadence: deleteField() }),
      'removing active': change({ active: deleteField() }),
      'no topics': change({ topics: [] }),
      '41 topics': change({ topics: Array.from({ length: 41 }, (_, i) => ALLOWED[i % ALLOWED.length]) }),
      'an unknown topic id': change({ topics: [GROUP_ID, 'not-a-topic'] }),
      'the non-subscribable group other': change({ topics: ['other'] }),
      'duplicate ids': change({ topics: [TOPIC_ID, TOPIC_ID] }),
      'topics is a string, not a list': change({ topics: TOPIC_ID }),
      'a topic that is not a string': change({ topics: [1] }),
      ...Object.fromEntries(FILTER_IDS.map((id) => [`the source filter ${id} alone`, change({ topics: [id] })])),
      'unknown cadence': change({ cadence: 'hourly' }),
      'cadence with different case': change({ cadence: 'Weekly' }),
      'unknown lang': change({ lang: 'fr' }),
      'lang with different case': change({ lang: 'HE' }),
      'lang is not a string': change({ lang: 1 }),
      'lang is null': change({ lang: null }),
      'active is the string "false"': change({ active: 'false' }),
      'active is null': change({ active: null }),
    };
    for (const [name, data] of Object.entries(badChanges)) {
      test(`denied: ${name}`, async () => {
        await seed(ALICE);
        await assertFails(update(data));
      });
    }

    test('denied: changing profile_id', async () => {
      await seed(ALICE, subscription({ profile_id: 'alice' }));
      await assertFails(update(change({ profile_id: 'someone-else' })));
    });

    test('denied: removing profile_id', async () => {
      await seed(ALICE, subscription({ profile_id: 'alice' }));
      await assertFails(update(change({ profile_id: deleteField() })));
    });

    test('denied: an unknown lang on a document without lang', async () => {
      await seed(ALICE, legacy());
      await assertFails(update(change({ lang: 'fr' })));
    });

    test('denied: replacing the whole document (setDoc) with valid choices', async () => {
      await seed(ALICE);
      const data = { ...subscription({ cadence: 'daily' }), updated_at: serverTimestamp() };
      await assertFails(setDoc(subscriberRef(userDb()), data));
    });

    test("denied: someone else's document (uid mismatch)", async () => {
      await seed(BOB, subscription({ email: `bob@${DOMAIN}` }));
      await assertFails(updateDoc(subscriberRef(userDb(), BOB), change({ active: false })));
    });

    for (const [name, token] of Object.entries(badTokens)) {
      test(`denied: own document, ${name}`, async () => {
        await seed(ALICE);
        await assertFails(update(change({ active: false }), userDb(ALICE, token)));
      });
    }

    test('denied: unauthenticated', async () => {
      await seed(ALICE);
      await assertFails(update(change({ active: false }), env.unauthenticatedContext().firestore()));
    });
  });

  describe('delete', () => {
    test('denied: deleting own document', async () => {
      await seed(ALICE);
      await assertFails(deleteDoc(subscriberRef(userDb())));
    });

    test('denied: deleting own cancelled document', async () => {
      await seed(ALICE, subscription({ active: false }));
      await assertFails(deleteDoc(subscriberRef(userDb())));
    });
  });

  describe('everything else', () => {
    test('denied: another collection', async () => {
      const db = userDb();
      await assertFails(setDoc(doc(db, 'other', ALICE), { a: 1 }));
      await assertFails(getDoc(doc(db, 'other', ALICE)));
    });

    test('denied: a subcollection of own document', async () => {
      const db = userDb();
      await assertFails(setDoc(doc(db, 'subscribers', ALICE, 'notes', 'x'), { a: 1 }));
      await assertFails(getDoc(doc(db, 'subscribers', ALICE, 'notes', 'x')));
    });
  });
});
