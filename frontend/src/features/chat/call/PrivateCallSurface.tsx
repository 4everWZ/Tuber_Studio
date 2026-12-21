import { PrivateCallDialog } from "./PrivateCallDialog";
import type { usePrivateCallSession } from "./usePrivateCallSession";

export function PrivateCallSurface({
  callSession,
  setPetSlotEl,
}: {
  callSession: ReturnType<typeof usePrivateCallSession>;
  setPetSlotEl: (el: HTMLDivElement | null) => void;
}) {
  return (
    <PrivateCallDialog
      open={callSession.dialogOpen}
      availability={callSession.availability}
      temporary={callSession.temporary}
      onTemporaryChange={callSession.setTemporary}
      spoken={callSession.spoken}
      liveSubtitle={callSession.liveSubtitle}
      receiptError={callSession.receiptError}
      canContinue={callSession.canContinue}
      continuing={Boolean(callSession.continueTurn)}
      onContinue={callSession.selectContinuation}
      topic={callSession.topic}
      onTopicChange={callSession.setTopic}
      optionsOpen={callSession.optionsOpen}
      onOptionsToggle={callSession.setOptionsOpen}
      inCall={callSession.inCall}
      callReady={callSession.callReady}
      callEphemeral={callSession.callEphemeral}
      statusText={callSession.statusText}
      muted={callSession.muted}
      showMute={callSession.showMute}
      silentVisualMode={callSession.silentVisualMode}
      onSilentVisualModeChange={callSession.setSilentVisualMode}
      visualState={callSession.visualState}
      cameraStream={callSession.cameraStream}
      screenStream={callSession.screenStream}
      onToggleCamera={callSession.toggleCamera}
      onToggleScreen={callSession.toggleScreen}
      onSwitchScreen={callSession.switchScreen}
      avatarProfilesOffered={callSession.avatarProfilesOffered}
      selectedProfile={callSession.selectedProfile}
      onSelectedProfileChange={callSession.setSelectedProfile}
      portraitActive={callSession.portraitActive}
      portraitUi={callSession.portraitUi}
      videoElRef={callSession.videoElRef}
      transcriptRecords={callSession.transcriptRecords}
      reviewConfig={callSession.reviewConfig}
      confirmHandoff={callSession.callWork.handoff}
      workInput={callSession.workInput}
      onWorkInputChange={callSession.setWorkInput}
      workSending={callSession.workSending}
      workAnswer={callSession.workAnswer}
      workError={callSession.workError}
      onSubmitWork={() => void callSession.submitWork()}
      workTasks={callSession.callWork.tasks}
      taskNote={callSession.callWork.taskNote}
      onReadTask={callSession.callWork.readTask}
      onStartCall={callSession.startCall}
      onToggleMute={callSession.toggleMute}
      onSmoothingChange={callSession.setSmoothing}
      onInterruptAnswer={callSession.interruptAnswer}
      onEndOrClose={callSession.endOrCloseDialog}
      onMinimize={callSession.minimizeDialog}
      onNativeClose={callSession.handleDialogNativeClose}
      onPetSlotChange={setPetSlotEl}
    />
  );
}
