import { useState, useEffect } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { callsApi, transcriptionApi } from '../services/api';
import { useSocketContext } from '../contexts/SocketContext';
import { Call, Transcription } from '../types';
import type { CallTimelineResponse } from '../types/callcenter';
import { ArrowLeft, Phone, Clock, Calendar, Mic, MicOff, FileText, Loader2, Play, Download, AlertCircle } from 'lucide-react';
import { format } from 'date-fns';
import { logger } from '../lib/logger';
import { mergeTranscript } from '../lib/transcriptMerge';
import { CallJourney } from './contacts/CallJourney';

interface TranscriptionEvent {
  /** The stored row's id (lib/transcriptMerge reconciles on it). */
  id?: number;
  call_sid: string;
  text: string;
  confidence: number;
  is_final: boolean;
  sequence: number;
  role: string;
  timestamp?: number;
}

// The stored lines, then the lines shown for this call (live ones from
// socket events) that they don't hold yet: one that landed while the read was
// in flight, or after it. Lines of a call this page showed before are dropped.
function keepLiveLines(stored: Transcription[], shown: Transcription[], callSid: string): Transcription[] {
  const thisCall = shown.filter((t) => String(t.call_id) === callSid);
  return mergeTranscript(stored, thisCall, (t) => t.id);
}

export default function CallDetails() {
  const { callSid } = useParams<{ callSid: string }>();
  const navigate = useNavigate();
  const { socket } = useSocketContext();
  const [call, setCall] = useState<Call | null>(null);
  // The route param may be a DB id (/call/123) or a SignalWire SID. The server
  // resolves either to the SID room, and every event is tagged with the SID,
  // so joining, filtering and leaving must all use the SID, not the raw param.
  // Falls back to the param, which is the SID when the route was opened with
  // one, and is the only value available before the call loads.
  const roomSid = call?.signalwireCallSid || callSid;
  const [transcriptions, setTranscriptions] = useState<Transcription[]>([]);
  const [liveTranscript, setLiveTranscript] = useState<string>('');
  const [isLoading, setIsLoading] = useState(true);
  const [isTranscribing, setIsTranscribing] = useState(false);
  const [summary, setSummary] = useState<string | null>(null);
  const [timeline, setTimeline] = useState<CallTimelineResponse | null>(null);
  const [isLoadingTimeline, setIsLoadingTimeline] = useState(true);
  const [timelineError, setTimelineError] = useState<string | null>(null);

  // Load call details
  useEffect(() => {
    if (!callSid) return;
    loadCallDetails();
    loadCallTimeline();
    // callSid is the trigger; the loader is recreated with the same callSid.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [callSid]);

  // Socket event listeners
  useEffect(() => {
    if (!roomSid || !socket) return;

    // Join the call-specific room.
    //
    // The token is not optional: the server's join_call handler rejects the
    // request outright when it is absent ("Missing call_sid or token") and
    // never adds this socket to the room, so none of this screen's live
    // transcript, status and summary updates would arrive.
    const joinCallRoom = () => {
      const token = localStorage.getItem('access_token');
      if (!token) return;
      socket.emit('join_call', { call_sid: roomSid, token });
    };
    joinCallRoom();

    // Room membership is per-connection state on the server. After a
    // reconnect the session is new and the old rooms are gone, but the
    // Socket.IO client object is reused, so this effect does not re-run and
    // nothing re-joins. `connect` fires on every reconnect, not just the
    // first, and the server's join_room is idempotent. Same reasoning as the
    // handler in ContactDetailView.
    // The lines spoken while the socket was down never arrive as events;
    // re-read them, quietly, on the same signal.
    const onReconnect = () => {
      joinCallRoom();
      void refreshTranscriptions();
    };
    socket.on('connect', onReconnect);

    // Listen for transcription events
    socket.on('transcription', handleTranscription);
    socket.on('call_status', handleCallStatus);
    socket.on('summary', handleSummary);

    return () => {
      socket.off('connect', onReconnect);
      socket.off('transcription', handleTranscription);
      socket.off('call_status', handleCallStatus);
      socket.off('summary', handleSummary);
      socket.emit('leave_call', { call_sid: roomSid });
    };
    // Handlers read roomSid, which is already a dependency. Re-subscribing for
    // each render-created handler would churn the live socket subscription.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [roomSid, socket]);

  const loadCallDetails = async () => {
    if (!callSid) return;

    setIsLoading(true);
    try {
      const response = await callsApi.get(callSid);
      setCall(response.data.call);
      setTranscriptions(prev => keepLiveLines(response.data.transcriptions || [], prev, callSid));
      // Transcribing only while both the call and its transcription are active
      const isCallActive = ['created', 'ringing', 'answered'].includes(response.data.call.status.toLowerCase());
      setIsTranscribing(response.data.call.transcriptionActive && isCallActive);
      setSummary(response.data.call.summary ?? null);
    } catch (error) {
      logger.error('Failed to load call details:', error);
    } finally {
      setIsLoading(false);
    }
  };

  // Re-read the stored transcript without the page's loading state.
  const refreshTranscriptions = async () => {
    if (!callSid) return;
    try {
      const response = await callsApi.get(callSid);
      setTranscriptions(prev => keepLiveLines(response.data.transcriptions || [], prev, callSid));
    } catch (error) {
      logger.debug('Could not refresh the transcript after a reconnect:', error);
    }
  };

  const loadCallTimeline = async () => {
    if (!callSid) return;
    setIsLoadingTimeline(true);
    setTimelineError(null);
    try {
      const response = await callsApi.getTimeline(callSid);
      setTimeline(response.data);
    } catch (error) {
      logger.error('Failed to load call journey:', error);
      setTimelineError('unavailable');
    } finally {
      setIsLoadingTimeline(false);
    }
  };

  const handleTranscription = (data: TranscriptionEvent) => {
    if (data.call_sid === roomSid) {
      // Add to live transcript
      setLiveTranscript(prev => {
        // 'system' rows are synthetic markers (AI-to-human handoff), not speech.
        const prefix = data.role === 'remote-caller' ? 'Caller: '
          : data.role === 'system' ? '· '
          : 'Agent: ';
        return prev + '\n' + prefix + data.text;
      });

      // Add to transcriptions list if final
      if (data.is_final) {
        // The stored row's id, so a re-read of the history reconciles on it.
        const id = data.id != null ? String(data.id) : `live-${Date.now()}`;
        setTranscriptions(prev => prev.some(t => String(t.id) === id) ? prev : [...prev, {
          id,
          call_id: callSid!,
          transcript: data.text,
          confidence: data.confidence,
          is_final: true,
          sequence_number: data.sequence,
          language: 'en-US',
          created_at: new Date().toISOString()
        }]);
      }
    }
  };

  const handleCallStatus = (data: { call_sid: string; status: string }) => {
    // No `&& call` gate and no direct read of `call`: this handler is
    // registered on the first render, when call is still null, and `call` is
    // deliberately not an effect dependency: so a captured value would stay
    // null forever and every status update would be dropped.
    if (data.call_sid === roomSid) {
      setCall(prev => (prev ? { ...prev, status: data.status } : prev));
      if (data.status === 'ended') {
        setIsTranscribing(false);
      }
      void loadCallTimeline();
    }
  };

  const handleSummary = (data: { call_sid: string; summary: string }) => {
    if (data.call_sid === roomSid) {
      setSummary(data.summary);
      setCall(prev => (prev ? { ...prev, summary: data.summary } : prev));
      logger.debug('Received summary:', data.summary);
    }
  };

  const toggleTranscription = async () => {
    if (!callSid || !call) return;

    try {
      const action = isTranscribing ? 'stop' : 'start';
      await transcriptionApi.control(callSid, action);
      setIsTranscribing(!isTranscribing);
      setCall({ ...call, transcriptionActive: !isTranscribing });
    } catch (error) {
      logger.error('Failed to toggle transcription:', error);
    }
  };

  const requestSummary = async () => {
    if (!callSid) return;

    try {
      await transcriptionApi.control(callSid, 'summarize');
    } catch (error) {
      logger.error('Failed to request summary:', error);
    }
  };

  const endCall = async () => {
    if (!callSid || !call) return;

    try {
      await callsApi.end(callSid);
      setCall({ ...call, status: 'ended' });
      setIsTranscribing(false);
      await loadCallTimeline();
    } catch (error) {
      logger.error('Failed to end call:', error);
    }
  };

  const formatDuration = (seconds?: number | null) => {
    if (!seconds) return '-';
    const minutes = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${minutes}:${secs.toString().padStart(2, '0')}`;
  };

  const getStatusColor = (status: string) => {
    switch (status.toLowerCase()) {
      case 'ended':
        return 'bg-green-100 text-green-800';
      case 'created':
        return 'bg-gray-100 text-gray-800';
      case 'ringing':
        return 'bg-yellow-100 text-yellow-800';
      case 'answered':
        return 'bg-blue-100 text-blue-800';
      default:
        return 'bg-gray-100 text-gray-800';
    }
  };

  if (isLoading) {
    return (
      <div className="min-h-full bg-gray-50 flex items-center justify-center">
        <Loader2 className="animate-spin h-8 w-8 text-gray-400" />
      </div>
    );
  }

  if (!call) {
    return (
      <div className="min-h-full bg-gray-50 p-6">
        <div className="max-w-7xl mx-auto">
          <button
            onClick={() => navigate('/')}
            className="flex items-center text-gray-600 hover:text-gray-900 mb-6"
          >
            <ArrowLeft className="h-5 w-5 mr-2" />
            Back to Dashboard
          </button>
          <div className="bg-white rounded-lg shadow-lg p-6 text-center">
            <p className="text-gray-500">Call not found</p>
          </div>
        </div>
      </div>
    );
  }

  const isActive = ['created', 'ringing', 'answered'].includes(call.status.toLowerCase());

  return (
    <div className="min-h-full bg-gray-50 p-6">
      <div className="max-w-7xl mx-auto">
        <button
          onClick={() => navigate('/')}
          className="flex items-center text-gray-600 hover:text-gray-900 mb-6"
        >
          <ArrowLeft className="h-5 w-5 mr-2" />
          Back to Dashboard
        </button>

        {/* Call Header */}
        <div className="bg-white rounded-lg shadow-lg p-6 mb-6">
          <div className="flex items-center justify-between">
            <div>
              <div className="flex items-center space-x-4">
                <Phone className="h-8 w-8 text-gray-400" />
                <div>
                  <h1 className="text-2xl font-bold text-gray-900">{call.destination}</h1>
                  <div className="flex items-center space-x-4 text-sm text-gray-500 mt-1">
                    <span className="flex items-center">
                      <Calendar className="h-3 w-3 mr-1" />
                      {format(new Date(call.createdAt), 'MMM d, yyyy h:mm a')}
                    </span>
                    <span className="flex items-center">
                      <Clock className="h-3 w-3 mr-1" />
                      {formatDuration(call.duration)}
                    </span>
                  </div>
                </div>
              </div>
            </div>
            <div className="flex items-center space-x-3">
              <span className={`px-3 py-1 text-sm font-medium rounded-full ${getStatusColor(call.status)}`}>
                {call.status}
              </span>
              {isTranscribing && isActive && (
                <span className="px-3 py-1 text-sm font-medium rounded-full bg-red-100 text-red-800 animate-pulse">
                  Live Transcribing
                </span>
              )}
            </div>
          </div>

          {/* Call Controls */}
          {isActive && (
            <div className="mt-6 flex space-x-3">
              <button
                onClick={toggleTranscription}
                className={`flex items-center px-4 py-2 text-sm font-medium text-white rounded-md ${
                  isTranscribing
                    ? 'bg-yellow-600 hover:bg-yellow-700'
                    : 'bg-blue-600 hover:bg-blue-700'
                }`}
              >
                {isTranscribing ? (
                  <>
                    <MicOff className="h-4 w-4 mr-2" />
                    Stop Transcription
                  </>
                ) : (
                  <>
                    <Mic className="h-4 w-4 mr-2" />
                    Start Transcription
                  </>
                )}
              </button>
              <button
                onClick={requestSummary}
                className="flex items-center px-4 py-2 text-sm font-medium text-white bg-purple-600 hover:bg-purple-700 rounded-md"
              >
                <FileText className="h-4 w-4 mr-2" />
                Get Summary
              </button>
              <button
                onClick={endCall}
                className="flex items-center px-4 py-2 text-sm font-medium text-white bg-red-600 hover:bg-red-700 rounded-md"
              >
                <Phone className="h-4 w-4 mr-2" />
                End Call
              </button>
            </div>
          )}
        </div>

        <div className="mb-6">
          <CallJourney
            timeline={timeline}
            isLoading={isLoadingTimeline}
            error={timelineError}
            variant="light"
          />
        </div>

        {/* Live Transcript */}
        {isActive && (isTranscribing || liveTranscript) && (
          <div className="bg-white rounded-lg shadow-lg p-6 mb-6">
            <h2 className="text-xl font-bold mb-4 flex items-center">
              <span className="animate-pulse text-red-500 mr-2">●</span>
              Live Transcript
            </h2>
            <div className="bg-gray-50 rounded-lg p-4 max-h-96 overflow-y-auto">
              <pre className="whitespace-pre-wrap font-mono text-sm text-gray-700">
                {liveTranscript || 'Waiting for speech...'}
              </pre>
            </div>
          </div>
        )}

        {/* Recording Player */}
        {call.recordingUrl && (
          <div className="bg-white rounded-lg shadow-lg p-6 mb-6">
            <h2 className="text-xl font-bold mb-4 flex items-center">
              <Play className="h-5 w-5 mr-2" />
              Call Recording
            </h2>
            <div className="bg-gray-50 rounded-lg p-4">
              <audio controls className="w-full">
                <source src={call.recordingUrl} type="audio/mpeg" />
                Your browser does not support the audio element.
              </audio>
              <div className="mt-3 flex justify-between items-center">
                <span className="text-sm text-gray-600">
                  Duration: {formatDuration(call.duration)}
                </span>
                <a
                  href={call.recordingUrl}
                  download
                  className="flex items-center text-blue-600 hover:text-blue-800 text-sm"
                >
                  <Download className="h-4 w-4 mr-1" />
                  Download Recording
                </a>
              </div>
            </div>
          </div>
        )}

        {/* Summary */}
        {(summary || call.summary) && (
          <div className="bg-white rounded-lg shadow-lg p-6 mb-6">
            <h2 className="text-xl font-bold mb-4 flex items-center">
              <FileText className="h-5 w-5 mr-2" />
              Call Summary
            </h2>
            <div className="bg-blue-50 border-l-4 border-blue-400 p-4">
              <div className="flex">
                <AlertCircle className="h-5 w-5 text-blue-400 mr-2 flex-shrink-0 mt-0.5" />
                <div className="text-gray-700 whitespace-pre-wrap">
                  {summary || call.summary}
                </div>
              </div>
            </div>
          </div>
        )}

        {/* Transcriptions */}
        <div className="bg-white rounded-lg shadow-lg p-6">
          <h2 className="text-xl font-bold mb-4">Transcription History</h2>
          {transcriptions.length === 0 ? (
            <p className="text-gray-500 text-center py-8">
              No transcriptions yet. Start transcribing to see the conversation here.
            </p>
          ) : (
            <div className="space-y-3">
              {transcriptions.map((trans, index) => (
                <div key={trans.id || index} className="border-l-4 border-blue-500 pl-4 py-2">
                  <p className="text-gray-900">{trans.transcript}</p>
                  <div className="flex items-center space-x-4 mt-1">
                    {trans.confidence != null && (
                      <span className="text-xs text-gray-500">
                        Confidence: {(trans.confidence * 100).toFixed(1)}%
                      </span>
                    )}
                    <span className="text-xs text-gray-500">
                      {format(new Date(trans.created_at), 'h:mm:ss a')}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
