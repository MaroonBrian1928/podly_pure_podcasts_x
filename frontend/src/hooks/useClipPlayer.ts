import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from 'react-hot-toast';
import type { VoiceClip } from '../services/api';

/** Plays one bounded span of an episode's processed audio at a time. */
export interface ClipPlayerState {
  activeClipKey: string | null;
  isPlaying: boolean;
  progress: number;
  playClip: (clipKey: string, clip: VoiceClip) => void;
  stopClip: () => void;
  /** Call before fetching a clip to play; the result says if it is still wanted. */
  claim: () => () => boolean;
}

export const NOOP_PLAYER: ClipPlayerState = {
  activeClipKey: null,
  isPlaying: false,
  progress: 0,
  playClip: () => {},
  stopClip: () => {},
  claim: () => () => false,
};

export function useClipPlayer(): ClipPlayerState {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const activeBoundsRef = useRef<{ start: number; end: number } | null>(null);
  const requestRef = useRef(0);
  const cancelLoadRef = useRef<(() => void) | null>(null);
  const [activeClipKey, setActiveClipKey] = useState<string | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);
  const [progress, setProgress] = useState(0);

  // Drops a clip that is still loading or starting; its late events are ignored.
  const cancelRequest = useCallback(() => {
    requestRef.current += 1;
    cancelLoadRef.current?.();
    cancelLoadRef.current = null;
  }, []);

  const stopClip = useCallback(() => {
    cancelRequest();
    if (audioRef.current) {
      audioRef.current.pause();
    }
    activeBoundsRef.current = null;
    setActiveClipKey(null);
    setIsPlaying(false);
    setProgress(0);
  }, [cancelRequest]);

  useEffect(() => {
    const audio = new Audio();
    audio.preload = 'metadata';
    audioRef.current = audio;

    const handleTimeUpdate = () => {
      const bounds = activeBoundsRef.current;
      if (!bounds) return;
      const span = Math.max(0.1, bounds.end - bounds.start);
      const elapsed = audio.currentTime - bounds.start;
      setProgress(Math.max(0, Math.min(1, elapsed / span)));
      if (audio.currentTime >= bounds.end) {
        audio.pause();
        setIsPlaying(false);
        setProgress(1);
      }
    };

    const handleEnded = () => {
      setIsPlaying(false);
      setProgress(1);
    };

    const handleError = () => {
      setIsPlaying(false);
      toast.error('Could not play processed audio clip');
    };

    audio.addEventListener('timeupdate', handleTimeUpdate);
    audio.addEventListener('ended', handleEnded);
    audio.addEventListener('error', handleError);

    return () => {
      cancelRequest();
      audio.pause();
      audio.removeEventListener('timeupdate', handleTimeUpdate);
      audio.removeEventListener('ended', handleEnded);
      audio.removeEventListener('error', handleError);
      audioRef.current = null;
    };
  }, [cancelRequest]);

  const playClip = useCallback(
    (clipKey: string, clip: VoiceClip) => {
      const audio = audioRef.current;
      if (!audio) return;

      cancelRequest();
      if (activeClipKey === clipKey && isPlaying) {
        audio.pause();
        setIsPlaying(false);
        return;
      }

      const request = requestRef.current;
      activeBoundsRef.current = {
        start: clip.processed_start,
        end: clip.processed_end,
      };
      setActiveClipKey(clipKey);
      setProgress(0);

      const startPlayback = () => {
        try {
          audio.currentTime = clip.processed_start;
        } catch {
          // Some browsers throw before metadata is ready; loadedmetadata handles it.
        }
        void audio
          .play()
          .then(() => {
            if (requestRef.current === request) setIsPlaying(true);
          })
          .catch(() => {
            if (requestRef.current !== request) return;
            setIsPlaying(false);
            toast.error('Browser blocked audio playback');
          });
      };

      const targetSrc = new URL(clip.audio_url, window.location.origin).href;
      if (audio.src !== targetSrc) {
        audio.pause();
        audio.src = clip.audio_url;
        const onLoaded = () => {
          audio.removeEventListener('loadedmetadata', onLoaded);
          cancelLoadRef.current = null;
          startPlayback();
        };
        audio.addEventListener('loadedmetadata', onLoaded);
        cancelLoadRef.current = () => {
          audio.removeEventListener('loadedmetadata', onLoaded);
          // Without a source the aborted load raises no error event, and
          // playing the same clip again starts a fresh load.
          audio.removeAttribute('src');
          audio.load();
        };
        audio.load();
      } else {
        startPlayback();
      }
    },
    [activeClipKey, cancelRequest, isPlaying]
  );

  const claim = useCallback(() => {
    cancelRequest();
    const request = requestRef.current;
    return () => requestRef.current === request;
  }, [cancelRequest]);

  return { activeClipKey, isPlaying, progress, playClip, stopClip, claim };
}
