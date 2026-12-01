import Foundation

struct Cup: Identifiable, Hashable {
    /// The cup's number, matching the Arduino and the table server: its spot in the
    /// formation, counted by level from the bottom-left cup (0). Cups are numbered
    /// when racked and again after every rearrangement.
    let id: Int
    var position: CupPosition
    var isRemoved = false
}

extension Formation {
    /// Fresh cups placed at this formation's positions, numbered by level.
    func makeCups() -> [Cup] {
        levelOrderedPositions.enumerated().map { Cup(id: $0.offset, position: $0.element) }
    }
}
