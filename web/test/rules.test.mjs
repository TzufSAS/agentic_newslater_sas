// Tests for web/firestore.rules on the Firestore emulator. Run from web/:
//   npm run test:rules
// (firebase emulators:exec starts the emulator for project demo-sas-digest: a demo- project is
// offline and never touches a real one; it needs Java 21). The company domain and the allowed
// topic ids are read from web/site.yaml and the generated rules, so the tests follow topics.yaml.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { after, before, beforeEach, describe, test } from 'node:test';

import { assertFails, assertSucceeds, initializeTestEnvironment } from '@firebase/rules-unit-testing';
import {
  Timestamp,
  collection,
  deleteDoc,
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
const ALLOWED = [
  ...(RULES.match(/function allowedTopicIds\(\)\s*\{\s*return\s*\[([^\]]*)\]/)?.[1] ?? '').matchAll(/'([^']+)'/g),
].map((m) => m[1]);
const TOPICS = JSON.parse(read('public/topics.json'));

const ALICE = 'alice-uid';
const BOB = 'bob-uid';
const ALICE_EMAIL = `alice@${DOMAIN}`;
const KEYS = ['email', 'topics', 'cadence', 'created_at', 'active'];

// A group id (= the whole group) and a sub-topic id from another group.
const GROUP_ID = TOPICS.groups[0].id;
const TOPIC_ID = TOPICS.groups[1].topics[0].id;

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

    // Identity: the document is otherwise valid (its email equals the token's).
    const badTokens = {
      'another domain': { email: 'alice@example.com' },
      'look-alike: company domain followed by another': { email: `alice@${DOMAIN}.evil.com` },
      'look-alike: company domain as a suffix of another label': { email: `alice@not${DOMAIN}` },
      'a subdomain of the company domain': { email: `alice@mail.${DOMAIN}` },
      'the company domain in the local part': { email: `${DOMAIN}@example.com` },
      'an unverified company address': { email_verified: false },
      'no email_verified claim': { email_verified: undefined },
    };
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

  describe('update and delete', () => {
    test('denied: updating own document', async () => {
      await assertSucceeds(setDoc(subscriberRef(userDb()), subscription()));
      await assertFails(updateDoc(subscriberRef(userDb()), { cadence: 'daily' }));
    });

    test('denied: deleting own document', async () => {
      await assertSucceeds(setDoc(subscriberRef(userDb()), subscription()));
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
