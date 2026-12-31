/** All prose that differs between the recorded page and the live page comes from here. */
export interface SourceWords {
  mark: string;
  notice: string;
  loadingTitle: string;
  loadingBody: string;
  errorFallback: string;
  emptyTitle: string;
  emptyBody: string;
  bannerErrorFallback: string;
  loadingMore: string;
  comparisonTitle: string;
  tableNote: string;
  dockLabel: string;
  playingWord: string;
  pausedWord: string;
  endedWord: string;
  noReport: string;
  downloadNotStarted: string;
  linkLive: string;
  linkReconnecting: string;
  linkRestartPaused: string;
  linkEnded: string;
  /** Only a live source shares its connection with the other windows of the browser. */
  linkElsewhere?: string;
  continueHere?: string;
  notCurrentElsewhere?: string;
  /** The page of one vehicle has no Play. */
  linkPausedHere?: string;
}

export const RECORDED_WORDS: SourceWords = {
  mark: 'Recorded replay',
  notice: 'Interactive replay of recorded diagnostic engine output using synthetic vehicle data.',
  loadingTitle: 'Loading the recorded comparison…',
  loadingBody: 'The recorded engine output is being read from this page only.',
  errorFallback: 'The recorded comparison is unavailable.',
  emptyTitle: 'No vehicles in this recording',
  emptyBody: 'There is no recorded comparison to show.',
  bannerErrorFallback: 'The recording could not continue.',
  loadingMore: 'Loading the rest of the recording…',
  comparisonTitle: 'Recorded comparison',
  tableNote: 'Recorded output only; not live monitoring.',
  dockLabel: 'Recording playback controls',
  playingWord: 'Playing',
  pausedWord: 'Paused',
  endedWord: 'Ended',
  noReport: 'No report yet',
  downloadNotStarted: 'Download not started.',
  linkLive: 'Live',
  linkReconnecting: 'Reconnecting — values are not current',
  linkRestartPaused: 'Paused by a backend restart',
  linkEnded: 'Ended',
};

export const LIVE_WORDS: SourceWords = {
  mark: 'Local live simulation, synthetic data',
  notice: 'Local live simulation with synthetic vehicle data. It does not monitor a vehicle.',
  loadingTitle: 'Loading the live comparison…',
  loadingBody: 'The live state is being read from the local backend.',
  errorFallback: 'The live comparison is unavailable.',
  emptyTitle: 'No vehicles in this live run',
  emptyBody: 'There is no live comparison to show.',
  bannerErrorFallback: 'The live comparison could not continue.',
  loadingMore: 'Loading the rest of the live run…',
  comparisonTitle: 'Live comparison',
  tableNote: 'Live output from the local backend.',
  dockLabel: 'Live simulation controls',
  playingWord: 'Running',
  pausedWord: 'Paused',
  endedWord: 'Ended',
  noReport: 'Not reported yet',
  downloadNotStarted: 'Download not started.',
  linkLive: 'Live link',
  linkReconnecting: 'Reconnecting — values are not current',
  linkRestartPaused: 'Paused by a backend restart — press Play to go on',
  linkEnded: 'Ended',
  linkElsewhere: 'The live connection is in another window. Values here are not current.',
  continueHere: 'Continue here',
  notCurrentElsewhere: 'These values are not current',
  linkPausedHere: 'Paused by a backend restart — the comparison can go on with Play',
};
