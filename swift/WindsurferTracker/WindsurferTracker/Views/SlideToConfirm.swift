import SwiftUI
import UIKit

/// Full-screen slide-to-confirm overlay (as on the watch): tap outside to cancel
struct SlideToConfirmOverlay: View {
    let title: String
    let message: String
    let fillColor: Color
    let onConfirm: () -> Void
    let onDismiss: () -> Void

    private let trackWidth: CGFloat = 260
    private let thumbSize: CGFloat = 56
    private let threshold: CGFloat = 0.85

    @State private var dragOffset: CGFloat = 0
    @State private var hasReachedThreshold = false

    private var maxDrag: CGFloat { trackWidth - thumbSize }
    private var progress: CGFloat { maxDrag > 0 ? min(max(dragOffset / maxDrag, 0), 1) : 0 }

    var body: some View {
        ZStack {
            Color.black.opacity(0.85)
                .ignoresSafeArea()
                .onTapGesture { onDismiss() }

            VStack(spacing: 16) {
                Text(title)
                    .font(.title2.bold())
                    .foregroundColor(fillColor)
                Text(message)
                    .font(.body)
                    .foregroundColor(.white)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 32)

                ZStack(alignment: .leading) {
                    RoundedRectangle(cornerRadius: thumbSize / 2)
                        .fill(Color(white: 0.25))
                        .frame(width: trackWidth, height: thumbSize)
                    Text("Slide to confirm")
                        .font(.subheadline)
                        .foregroundColor(Color(white: 0.7))
                        .frame(width: trackWidth, height: thumbSize)
                        .opacity(1 - progress)
                    RoundedRectangle(cornerRadius: thumbSize / 2)
                        .fill(fillColor.opacity(progress >= threshold ? 0.8 : 0.4))
                        .frame(width: dragOffset + thumbSize, height: thumbSize)
                    Circle()
                        .fill(Color.white)
                        .frame(width: thumbSize, height: thumbSize)
                        .overlay(Image(systemName: "chevron.right.2").foregroundColor(fillColor))
                        .offset(x: dragOffset)
                        .gesture(
                            DragGesture()
                                .onChanged { value in
                                    dragOffset = min(max(value.translation.width, 0), maxDrag)
                                    let p = dragOffset / maxDrag
                                    if p >= threshold && !hasReachedThreshold {
                                        hasReachedThreshold = true
                                        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
                                    } else if p < threshold {
                                        hasReachedThreshold = false
                                    }
                                }
                                .onEnded { _ in
                                    if dragOffset / maxDrag >= threshold {
                                        onConfirm()
                                    }
                                    withAnimation(.spring(response: 0.3, dampingFraction: 0.6)) {
                                        dragOffset = 0
                                    }
                                    hasReachedThreshold = false
                                }
                        )
                }
                .frame(width: trackWidth, height: thumbSize)

                Button("Cancel") { onDismiss() }
                    .foregroundColor(.white)
                    .padding(.top, 8)
            }
        }
    }
}
