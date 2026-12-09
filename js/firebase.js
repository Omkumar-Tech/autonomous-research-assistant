/**
 * Firebase Authentication, Cloud Firestore, & optional Analytics wrapper.
 * Uses official Firebase v11 modular ES modules and initializes once.
 */

const FIREBASE_VERSION = "11.1.0";
const BASE_CDN = `https://www.gstatic.com/firebasejs/${FIREBASE_VERSION}`;

let sdkState = null;
let initPromise = null;

function toIsoString(value) {
  if (!value) return "";
  if (typeof value.toDate === "function") {
    return value.toDate().toISOString();
  }
  return String(value);
}

function buildResearchTitle(queryText) {
  const normalized = String(queryText || "").replace(/\s+/g, " ").trim();
  if (normalized.length <= 90) return normalized || "Untitled Research";
  return `${normalized.slice(0, 87)}...`;
}

function assertAuthenticatedOwner(uid) {
  const currentUser = sdkState?.auth?.currentUser;
  if (!currentUser) {
    throw new Error("Authentication required to access research records.");
  }
  if (!uid || currentUser.uid !== uid) {
    throw new Error("Access denied: user identity mismatch.");
  }
  return currentUser;
}

export async function initFirebase(firebaseConfig) {
  if (!firebaseConfig) {
    return null;
  }
  if (sdkState) {
    return sdkState;
  }
  if (initPromise) {
    return initPromise;
  }

  initPromise = (async () => {
    const [appMod, authMod, fsMod] = await Promise.all([
      import(`${BASE_CDN}/firebase-app.js`),
      import(`${BASE_CDN}/firebase-auth.js`),
      import(`${BASE_CDN}/firebase-firestore.js`),
    ]);

    const app = appMod.getApps().length
      ? appMod.getApp()
      : appMod.initializeApp(firebaseConfig);
    const auth = authMod.getAuth(app);
    const db = fsMod.getFirestore(app);

    let analytics = null;
    if (firebaseConfig.measurementId) {
      try {
        const analyticsMod = await import(`${BASE_CDN}/firebase-analytics.js`);
        if (await analyticsMod.isSupported()) {
          analytics = analyticsMod.getAnalytics(app);
        }
      } catch {
        analytics = null;
      }
    }

    sdkState = { app, auth, db, analytics, authMod, fsMod };
    return sdkState;
  })();

  try {
    return await initPromise;
  } catch (err) {
    initPromise = null;
    throw err;
  }
}

export function mapAuthError(err) {
  const code = err?.code || "";
  switch (code) {
    case "auth/invalid-email":
    case "auth/missing-email":
      return "Please enter a valid email address.";
    case "auth/user-disabled":
      return "This account has been disabled.";
    case "auth/user-not-found":
    case "auth/wrong-password":
    case "auth/invalid-credential":
      return "Invalid email or password. Please check your credentials and try again.";
    case "auth/email-already-in-use":
      return "An account with this email already exists. Try logging in instead.";
    case "auth/weak-password":
      return "Password must be at least 6 characters long.";
    case "auth/too-many-requests":
      return "Too many attempts. Please wait a moment and try again.";
    case "auth/network-request-failed":
      return "Network error contacting Firebase. Check your connection and try again.";
    case "auth/popup-closed-by-user":
      return "Google sign-in popup was closed before completing.";
    case "auth/operation-not-allowed":
      return "This sign-in provider is not enabled in your Firebase Authentication console.";
    default:
      return err?.message || "Authentication failed. Please try again.";
  }
}

export function observeAuth(onChange) {
  if (!sdkState) {
    onChange(null);
    return () => {};
  }
  return sdkState.authMod.onAuthStateChanged(sdkState.auth, onChange);
}

export async function setAuthPersistence(rememberSession) {
  if (!sdkState) return;
  const persistence = rememberSession
    ? sdkState.authMod.browserLocalPersistence
    : sdkState.authMod.browserSessionPersistence;
  await sdkState.authMod.setPersistence(sdkState.auth, persistence);
}

export async function loginEmail(email, password, rememberSession) {
  if (!sdkState) throw new Error("Firebase is not configured.");
  await setAuthPersistence(rememberSession);
  return sdkState.authMod.signInWithEmailAndPassword(sdkState.auth, email, password);
}

export async function signupEmail(email, password, rememberSession) {
  if (!sdkState) throw new Error("Firebase is not configured.");
  await setAuthPersistence(rememberSession);
  return sdkState.authMod.createUserWithEmailAndPassword(sdkState.auth, email, password);
}

export async function sendPasswordReset(email) {
  if (!sdkState) throw new Error("Firebase is not configured.");
  return sdkState.authMod.sendPasswordResetEmail(sdkState.auth, email);
}

export async function loginGoogle(rememberSession) {
  if (!sdkState) throw new Error("Firebase is not configured.");
  await setAuthPersistence(rememberSession);
  const provider = new sdkState.authMod.GoogleAuthProvider();
  return sdkState.authMod.signInWithPopup(sdkState.auth, provider);
}

export async function logoutFirebase() {
  if (!sdkState) return;
  await sdkState.authMod.signOut(sdkState.auth);
}

export async function getIdToken() {
  const user = sdkState?.auth?.currentUser;
  if (!user) {
    throw new Error("You must be logged in to perform this action.");
  }
  return user.getIdToken();
}

/**
 * Persist basic user profile document at users/{userId}/profile/info.
 */
export async function syncUserProfile(user) {
  if (!sdkState || !user?.uid) return;
  assertAuthenticatedOwner(user.uid);
  const { db, fsMod } = sdkState;
  const profileRef = fsMod.doc(db, "users", user.uid, "profile", "info");
  const existing = await fsMod.getDoc(profileRef);

  const payload = {
    userId: user.uid,
    email: user.email || "",
    emailVerified: Boolean(user.emailVerified),
    provider: (user.providerData || []).map((p) => p.providerId).join(", ") || "password",
    lastLoginAt: fsMod.serverTimestamp(),
    updatedAt: fsMod.serverTimestamp(),
  };

  if (!existing.exists()) {
    payload.createdAt = fsMod.serverTimestamp();
  }

  await fsMod.setDoc(profileRef, payload, { merge: true });
}

/**
 * Save or update a research document at users/{userId}/research/{researchId}.
 */
export async function saveResearchSession(uid, job) {
  if (!sdkState) {
    throw new Error("Firestore is not configured.");
  }
  assertAuthenticatedOwner(uid);

  const { db, fsMod } = sdkState;
  const researchId = job.jobId || job.researchId;
  const ref = fsMod.doc(db, "users", uid, "research", researchId);
  const existing = await fsMod.getDoc(ref);

  if (existing.exists() && existing.data()?.userId !== uid) {
    throw new Error("Access denied: cannot update another user's research record.");
  }

  const queryText = String(job.query || job.objective || "").trim();
  const payload = {
    userId: uid,
    researchId,
    title: String(job.title || buildResearchTitle(queryText)),
    query: queryText,
    objective: queryText,
    status: job.status,
    currentStep: job.currentStep || "understand_objective",
    steps: job.steps || [],
    plan: job.plan || [],
    sources: (job.sources || []).map((s) => ({
      title: String(s.title || ""),
      url: String(s.url || ""),
      snippet: String(s.snippet || "").slice(0, 400),
      tool: String(s.tool || ""),
    })),
    activityLog: (job.activityLog || []).slice(-40),
    analysis: job.analysis || null,
    adaptations: job.adaptations || [],
    report: job.report || null,
    error: job.error || null,
    updatedAt: fsMod.serverTimestamp(),
  };

  if (!existing.exists()) {
    payload.createdAt = fsMod.serverTimestamp();
  }

  await fsMod.setDoc(ref, payload, { merge: true });
}

/**
 * Retrieve all research records owned by uid from users/{userId}/research.
 */
export async function listUserResearchSessions(uid) {
  if (!sdkState) {
    throw new Error("Firestore is not configured.");
  }
  assertAuthenticatedOwner(uid);

  const { db, fsMod } = sdkState;
  const colRef = fsMod.collection(db, "users", uid, "research");
  const q = fsMod.query(colRef, fsMod.orderBy("updatedAt", "desc"));
  const snapshot = await fsMod.getDocs(q);
  const sessions = [];

  snapshot.forEach((docSnap) => {
    const data = docSnap.data();
    if (data && data.userId === uid) {
      sessions.push({
        ...data,
        jobId: data.researchId || docSnap.id,
        objective: data.query || data.objective || data.title || "",
        createdAt: toIsoString(data.createdAt),
        updatedAt: toIsoString(data.updatedAt),
      });
    }
  });

  return sessions;
}

/**
 * Delete a research record after verifying ownership.
 */
export async function deleteResearchSession(uid, researchId) {
  if (!sdkState) {
    throw new Error("Firestore is not configured.");
  }
  assertAuthenticatedOwner(uid);

  const { db, fsMod } = sdkState;
  const ref = fsMod.doc(db, "users", uid, "research", researchId);
  const existing = await fsMod.getDoc(ref);
  if (!existing.exists()) {
    return;
  }
  if (existing.data()?.userId !== uid) {
    throw new Error("Access denied: cannot delete another user's research record.");
  }
  await fsMod.deleteDoc(ref);
}
