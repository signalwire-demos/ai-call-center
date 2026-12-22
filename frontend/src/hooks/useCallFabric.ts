/**
 * useCallFabric: the CallFabricContext behind the interface of the original
 * standalone hook, for components that still use it. The context holds a
 * single shared client instance (no duplicate ICE gathering), so every
 * component sees the same call state.
 */

import { useCallFabricContext } from '../contexts/CallFabricContext';

export const useCallFabric = () => {
  const context = useCallFabricContext();

  // Map context values to the original hook interface for backwards compatibility
  return {
    // State
    client: context.client,
    activeCall: context.activeCall,
    isOnline: context.isOnline,
    isInitializing: context.isInitializing || context.isChangingStatus,
    error: context.error || context.conferenceJoinError,
    callState: context.callState,
    isMuted: context.isMuted,
    micPermission: context.micPermission,

    // Conference state
    isInConference: context.isInConference,
    agentConference: context.agentConference,
    agentStatus: context.agentStatus,
    isClientReady: context.isClientReady,
    connectedCustomer: context.connectedCustomer,
    clearConnectedCustomer: context.clearConnectedCustomer,

    // Actions
    initializeClient: context.initializeClient,
    goOnline: async () => {
      // Going online means going 'available' (no conference is joined until
      // a call is assigned)
      await context.setAgentStatus('available');
    },
    goOffline: async () => {
      await context.setAgentStatus('offline');
    },
    makeCall: context.makeCall,
    hangup: context.hangup,
    answerCall: context.answerCall,
    requestMicPermission: context.requestMicPermission,

    // Call controls
    mute: context.mute,
    unmute: context.unmute,
    hold: context.hold,
    unhold: context.unhold,
    sendDigits: context.sendDigits,

    // Status controls
    setAgentStatus: context.setAgentStatus,
  };
};
