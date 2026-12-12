import { create } from 'zustand';
import { persist } from 'zustand/middleware';

interface ChatState {
  activeConversationId: string | null;
  activeRunsByConversation: Record<string, string>;
  sidebarCollapsed: boolean;
  setActiveConversationId: (id: string | null) => void;
  setActiveRun: (conversationId: string, runId: string | null) => void;
  getActiveRun: (conversationId: string | null) => string | null;
  toggleSidebar: () => void;
  resetChatState: () => void;
}

export const useChatStore = create<ChatState>()(
  persist(
    (set, get) => ({
      activeConversationId: null,
      activeRunsByConversation: {},
      sidebarCollapsed: false,
      setActiveConversationId: (id) => set({ activeConversationId: id }),
      setActiveRun: (conversationId, runId) =>
        set((state) => {
          const next = { ...state.activeRunsByConversation };
          if (runId) {
            next[conversationId] = runId;
          } else {
            delete next[conversationId];
          }
          return { activeRunsByConversation: next };
        }),
      getActiveRun: (conversationId) => {
        if (!conversationId) return null;
        return get().activeRunsByConversation[conversationId] ?? null;
      },
      toggleSidebar: () =>
        set((state) => ({ sidebarCollapsed: !state.sidebarCollapsed })),
      resetChatState: () =>
        set({ activeConversationId: null, activeRunsByConversation: {} }),
    }),
    {
      name: 'chatbi-olist-chat-v1',
      partialize: (state) => ({
        activeConversationId: state.activeConversationId,
        activeRunsByConversation: state.activeRunsByConversation,
      }),
    },
  ),
);
