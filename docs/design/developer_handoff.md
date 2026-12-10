# CHaRM-AI — Developer Handoff (Pixel-Perfect)

**Reference frame:** 1920×1080 PNG  
**Goal:** Implement UI to match reference images using **image overlay** method.

## Files
- `screens/SCR-01_Welcome_1920x1080.png` — Welcome (collapsed sidebar)
- `screens/SCR-02_SidebarOpen_1920x1080.png` — Welcome + Sidebar Open
- `screens/SCR-03_Chat_1920x1080.png` — Chat + Sidebar Open
- `assets/logo.png` — Logo

---

## Pixel-perfect build method (required)
1. Put the screen PNG as a fixed overlay in dev (opacity **40–60%**).
2. Build UI underneath and align until it matches.
3. Disable overlay for production.

**Tolerance:** ±2px for spacing/positioning. Borders + radii must visually match.

---

## Responsive rules
Breakpoints:
- **Desktop:** ≥1200px
- **Tablet:** 768–1199px
- **Mobile:** ≤767px

Navigation:
- Tablet/Mobile: **hamburger → left drawer**
- Drawer closes on overlay click and **ESC**

---

## Navigation (left)
**Logo + Chats + Settings**

States:
- **Collapsed:** icon-only (SCR-01)
- **Expanded:** full panel (SCR-02, SCR-03)

---

## Interactions
- Enter / send icon submits prompt
- Suggestion chip inserts text (optional auto-send)
- Conversation click opens chat
- Like/dislike toggles state (2nd click removes)

---

## Done checklist
- [ ] SCR-01/02/03 match overlay PNGs at 1920×1080
- [ ] Sidebar collapsed/expanded match
- [ ] Welcome composer layout matches
- [ ] Chat container + composer match
- [ ] Drawer behavior works on ≤1199px
