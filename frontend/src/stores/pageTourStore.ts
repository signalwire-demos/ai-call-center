/**
 * Whether the live call tab is in the middle of pointing at one of its boxes.
 * The caller's page has its own hint, on Take over, that belongs after those:
 * it waits while this is set, so two hints are never up at once.
 */
import { create } from 'zustand';

interface PageTourState {
  pointing: boolean;
  setPointing: (pointing: boolean) => void;
  /** The caller page's own last hint, on its tabs, is up. The hints on the
   * call controls come after it. */
  tabsHintUp: boolean;
  setTabsHintUp: (up: boolean) => void;
  /** The Assist rail is open beside the call with its assistant in it: the
   * page's sequence has a hint for it, second, after the transcript's. */
  assistOnScreen: boolean;
  setAssistOnScreen: (on: boolean) => void;
  /** The sequence has reached that hint; the rail draws it. */
  pointingAtAssist: boolean;
  setPointingAtAssist: (pointing: boolean) => void;
}

export const usePageTourStore = create<PageTourState>((set) => ({
  pointing: false,
  setPointing: (pointing) => set({ pointing }),
  tabsHintUp: false,
  setTabsHintUp: (tabsHintUp) => set({ tabsHintUp }),
  assistOnScreen: false,
  setAssistOnScreen: (assistOnScreen) => set({ assistOnScreen }),
  pointingAtAssist: false,
  setPointingAtAssist: (pointingAtAssist) => set({ pointingAtAssist }),
}));
