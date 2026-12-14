import QtQuick
import QtQuick.Window
import QtQuick.Layouts
import QtQuick.Effects
import QtQuick.Shapes

Window {
    id: win
    flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
    color: "transparent"
    // Shown/hidden imperatively from Python via showFullScreen()/hide().

    // --- data pushed from Python --------------------------------------
    property string mode: "grid"      // "grid" | "arrows" | "ring"
    property int rows: 3
    property int cols: 3
    property var cells: []            // [{title, icon, app}]
    property int sel: 0               // selected linear index (grid)
    property string accent: "#4CC2FF" // Win11 accent
    property color cellColor: "#202228"  // shared: tile ("mount") base
    property color hlColor: "#382E1F"    // shared: app-cell highlight
    property color arrowColor: "#CFC5AF"    // gaze-move: the 8 arrows
    property color centerColor: "#CFC5AF"   // gaze-move: centre ring
    property color pointerColor: "#CFC5AF"  // gaze-move: cursor-follow ring
    property string arrowDir: ""      // focused compass dir ("" = centre)
    property real ringX: 0            // cursor-ring centre (ring mode)
    property real ringY: 0
    property real jumpX: 0            // gaze-jump landing point (logical px)
    property real jumpY: 0
    property int jumpTick: 0          // bump to (re)play the landing ripple
    // Water ripple over a snapshot of the screen around the landing point
    // (image://ripple). Off (no snapshot) -> the drawn rings instead.
    property bool rippleOn: false
    property string rippleSrc: ""
    property real rippleX: 0          // snapshot rect in window logical px
    property real rippleY: 0
    property real rippleW: 1
    property real rippleH: 1
    property real rippleCX: 0         // landing point, snapshot px
    property real rippleCY: 0
    property real rippleTexW: 1       // snapshot size, px
    property real rippleTexH: 1
    property real rippleRadius: 1     // wave travel, snapshot px
    property real rippleAmp: 10       // displacement, snapshot px
    property real rippleTintMix: 0    // >0: colour the wave (snap cue)
    // Landing colours; a jump that snapped onto a clickable thing comes in
    // light orange (the "Visual cue" option, see
    // mouse_controller.SNAP_NOTIFY_COLOUR).
    property color jumpRingColor: "#FFFFFF"
    property color jumpDotColor: "#80868B"
    // Content fade (the acrylic backdrop is a native effect and appears
    // instantly; the foreground fades in/out over it). Driven from Python.
    property real contentOpacity: 0
    // Grid tools' frosted backdrop: a small snapshot of the monitor taken
    // before showing (image://backdrop), blurred and tinted here instead
    // of DWM acrylic (see BACKDROP_W in overlay_main.py).
    property bool backdropOn: false
    property string backdropSrc: ""
    property color backdropTint: "#B0141210"
    // Grid notice: flash one cell and show a short message (e.g. the
    // clipboard's "Added to pinned"). Bump noticeTick to play it.
    property int noticeCell: -1
    property string noticeText: ""
    property color noticeColor: "#D9622B"
    property int noticeTick: 0
    // Grid setup message (no confirm / exit gesture, no items), shown in
    // the middle for as long as the grid is up.
    property string centerMessage: ""

    signal escPressed()

    // Gaze-jump ripple size, as a share of the screen height: the same on
    // every resolution and display scaling. 1.0 = the size it was designed
    // at (a 1440-unit-high screen: 4K at 150 %).
    readonly property real jumpUnit: height / 1440

    // Drop shadow rendered at a reduced resolution: a blurred black copy of
    // `target`, drawn under it. Only the shadow is low-res (at most
    // maxShadowW device px across the screen); the target itself is drawn
    // without a layer, so text and edges stay sharp. Looks like
    // MultiEffect's own shadow. `knockout` keeps the shadow from showing
    // through a translucent (or faded) target. The target must sit at the shadow's
    // level with no transform of its own: put scale / opacity on a shared
    // parent.
    component LowShadow: Item {
        id: sh
        required property Item target
        property color color: "#5A000000"
        property real blur: 0.7          // as MultiEffect.shadowBlur
        property real offsetY: 10
        property bool knockout: true
        property int maxShadowW: 1280
        readonly property real pad: 40   // room for the blur (blurMax 32)
        readonly property real dpr: Screen.devicePixelRatio > 0 ? Screen.devicePixelRatio : 1
        // shrink of the shadow pipeline in logical units (1 = full res)
        readonly property real k: Math.min(1, maxShadowW / Math.max(1, Screen.width * dpr))
        x: target.x - pad; y: target.y - pad + offsetY
        width: target.width + pad * 2; height: target.height + pad * 2
        ShaderEffectSource {
            id: shSrc
            visible: false
            sourceItem: sh.target
            sourceRect: Qt.rect(-sh.pad, -sh.pad, sh.width, sh.height)
            width: sh.width * sh.k; height: sh.height * sh.k
            textureSize: Qt.size(Math.max(1, Math.ceil(width * sh.dpr)),
                                 Math.max(1, Math.ceil(height * sh.dpr)))
        }
        // The target as it sits on screen, for the knockout.
        ShaderEffectSource {
            id: shMask
            visible: false
            live: sh.knockout
            sourceItem: sh.knockout ? sh.target : null
            sourceRect: Qt.rect(-sh.pad, -sh.pad + sh.offsetY, sh.width, sh.height)
            width: shSrc.width; height: shSrc.height
            textureSize: shSrc.textureSize
        }
        MultiEffect {
            width: shSrc.width; height: shSrc.height
            transformOrigin: Item.TopLeft
            scale: 1 / sh.k
            source: shSrc
            autoPaddingEnabled: false
            brightness: -1
            blurEnabled: true
            blur: sh.blur
            blurMax: Math.max(1, Math.round(32 * sh.k))
            maskEnabled: sh.knockout
            maskSource: shMask
            maskInverted: true
            // knock out only well inside the target: its anti-aliased
            // edge keeps the shadow under it (no light fringe)
            maskThresholdMin: 0.5
            maskSpreadAtMin: 0.2
            opacity: sh.color.a
        }
    }

    // Card geometry derived from the screen + grid so the layout always
    // fills the screen with comfortable gutters.
    readonly property real gutter: Math.round(Math.min(width, height) * 0.022)
    readonly property real marginX: Math.round(width * 0.06)
    readonly property real marginY: Math.round(height * 0.08)
    readonly property real cellW: (width - marginX * 2 - gutter * (cols - 1)) / cols
    readonly property real cellH: (height - marginY * 2 - gutter * (rows - 1)) / rows

    function cellX(i) { return marginX + (i % cols) * (cellW + gutter) }
    function cellY(i) { return marginY + Math.floor(i / cols) * (cellH + gutter) }

    readonly property var dirs: [
        {name: "N",  dx: 0,  dy: -1}, {name: "NE", dx: 1,  dy: -1},
        {name: "E",  dx: 1,  dy: 0},  {name: "SE", dx: 1,  dy: 1},
        {name: "S",  dx: 0,  dy: 1},  {name: "SW", dx: -1, dy: 1},
        {name: "W",  dx: -1, dy: 0},  {name: "NW", dx: -1, dy: -1}
    ]

    Item {
        id: backdrop
        anchors.fill: parent
        visible: win.backdropOn && win.mode === "grid"
        opacity: win.contentOpacity
        Behavior on opacity { NumberAnimation { duration: 300; easing.type: Easing.OutCubic } }
        Image {
            id: bdImg
            visible: false
            source: win.backdropSrc
            cache: false
            smooth: true
        }
        MultiEffect {
            source: bdImg
            visible: bdImg.status === Image.Ready
            width: bdImg.sourceSize.width; height: bdImg.sourceSize.height
            transformOrigin: Item.TopLeft
            scale: win.width / Math.max(1, bdImg.sourceSize.width)
            autoPaddingEnabled: false
            blurEnabled: true
            blur: 1.0
            blurMax: 32
        }
        Rectangle {
            anchors.fill: parent
            color: win.backdropTint
        }
    }

    Item {
        id: content
        anchors.fill: parent
        focus: true
        opacity: win.contentOpacity
        Behavior on opacity { NumberAnimation { duration: 300; easing.type: Easing.OutCubic } }
        Keys.onEscapePressed: win.escPressed()

        // ============================== GRID =========================== //
        Item {
            anchors.fill: parent
            visible: win.mode === "grid"
            Repeater {
                model: win.mode === "grid" ? win.cells : []
                delegate: Item {
                    id: tile
                    required property int index
                    required property var modelData
                    readonly property bool isSel: index === win.sel

                    x: win.cellX(index); y: win.cellY(index)
                    width: win.cellW; height: win.cellH

                    transformOrigin: Item.Center
                    scale: isSel ? 1.085 : 1.0
                    z: isSel ? 2 : 0
                    Behavior on scale { NumberAnimation { duration: 190; easing.type: Easing.OutBack; easing.overshoot: 1.1 } }

                    LowShadow {
                        target: tileBody
                        color: tile.isSel ? "#73000000" : "#5A000000"
                        blur: tile.isSel ? 0.95 : 0.5
                        offsetY: tile.isSel ? 16 : 8
                        Behavior on blur { NumberAnimation { duration: 190 } }
                        Behavior on offsetY { NumberAnimation { duration: 190 } }
                    }

                  Rectangle {
                    id: tileBody
                    anchors.fill: parent
                    radius: Math.round(Math.min(width, height) * 0.10)
                    // Shared colours: app-specific cells use the highlight
                    // colour, the rest the cell ("mount") colour; selection
                    // is a brighter alpha of the same base.
                    color: {
                        var base = tile.modelData.app ? win.hlColor : win.cellColor
                        return Qt.rgba(base.r, base.g, base.b,
                                       tile.isSel ? 0.95 : 0.72)
                    }
                    Behavior on color { ColorAnimation { duration: 160 } }

                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: Math.round(parent.height * 0.10)
                        spacing: Math.round(parent.height * 0.04)
                        Image {
                            Layout.alignment: Qt.AlignHCenter
                            Layout.fillHeight: true
                            Layout.fillWidth: true
                            source: modelData.icon ? "file:///" + modelData.icon : ""
                            visible: modelData.icon ? true : false
                            fillMode: Image.PreserveAspectFit
                            smooth: true; mipmap: true
                            sourceSize.width: 256; sourceSize.height: 256
                        }
                        Text {
                            Layout.alignment: Qt.AlignHCenter
                            Layout.fillWidth: true
                            text: modelData.title || ""
                            color: "#F3F3F3"
                            font.family: "Segoe UI Variable Display"
                            font.pixelSize: Math.max(14, Math.round(parent.height * (modelData.icon ? 0.11 : 0.22)))
                            font.bold: true
                            horizontalAlignment: Text.AlignHCenter
                            elide: Text.ElideRight
                            maximumLineCount: 2
                            wrapMode: Text.WordWrap
                        }
                    }
                  }
                }
            }

            // Notice flash: the cell glows in the notice colour and a ring
            // swells off it, fading out.
            Rectangle {
                id: noticeFlash
                property real p: 1
                visible: win.noticeCell >= 0 && p < 1
                x: win.cellX(Math.max(0, win.noticeCell))
                y: win.cellY(Math.max(0, win.noticeCell))
                width: win.cellW; height: win.cellH
                radius: Math.round(Math.min(width, height) * 0.10)
                z: 5
                transformOrigin: Item.Center
                scale: 1.0 + 0.14 * p
                opacity: 1 - p
                color: Qt.rgba(win.noticeColor.r, win.noticeColor.g,
                               win.noticeColor.b, 0.45)
                border.width: Math.max(4, Math.round(16 * (1 - p)))
                border.color: win.noticeColor
                antialiasing: true
                NumberAnimation on p {
                    id: noticeFlashAnim
                    running: false
                    from: 0; to: 1; duration: 750; easing.type: Easing.OutCubic
                }
            }
        }

        // Setup message: a card in the middle of the screen.
        Rectangle {
            visible: win.mode === "grid" && win.centerMessage !== ""
            z: 20
            anchors.centerIn: parent
            width: Math.round(win.width * 0.6)
            height: centerLabel.implicitHeight + Math.round(win.height * 0.08)
            radius: Math.round(win.height * 0.025)
            color: "#F0202124"
            border.width: 3
            border.color: win.noticeColor
            Text {
                id: centerLabel
                anchors.centerIn: parent
                width: parent.width - Math.round(win.height * 0.08)
                text: win.centerMessage
                color: "#F3F3F3"
                font.family: "Segoe UI Variable Display"
                font.pixelSize: Math.max(16, Math.round(win.height * 0.03))
                font.bold: true
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.Wrap
                lineHeight: 1.25
            }
        }

        // Notice message: a pill in the top margin, in for ~2 s.
        Rectangle {
            id: noticeToast
            visible: win.mode === "grid" && opacity > 0
            opacity: 0
            z: 10
            height: Math.max(40, Math.round(win.marginY * 0.66))
            width: noticeLabel.implicitWidth + height * 1.2
            radius: height / 2
            anchors.horizontalCenter: parent.horizontalCenter
            y: Math.round((win.marginY - height) / 2)
            color: "#E6202124"
            border.width: 3
            border.color: win.noticeColor
            Text {
                id: noticeLabel
                anchors.centerIn: parent
                text: win.noticeText
                color: "#F3F3F3"
                font.family: "Segoe UI Variable Display"
                font.pixelSize: Math.round(parent.height * 0.46)
                font.bold: true
            }
            SequentialAnimation {
                id: noticeToastAnim
                NumberAnimation { target: noticeToast; property: "opacity"; to: 1; duration: 150 }
                PauseAnimation { duration: 1700 }
                NumberAnimation { target: noticeToast; property: "opacity"; to: 0; duration: 400 }
            }
        }

        Connections {
            target: win
            function onNoticeTickChanged() {
                noticeFlashAnim.restart()
                noticeToastAnim.restart()
            }
        }

        // ============================ ARROWS =========================== //
        // Gaze move: 8 compass arrows + a centre ring target. Drawn in QML
        // (NOT PNG images) so the arrow colour (arrowColor) is applied
        // directly — the colorized PNGs were rendering grey. The arrow you
        // look toward is enlarged + fully opaque; the rest sit dimmer.
        Item {
            anchors.fill: parent
            visible: win.mode === "arrows"

            readonly property real cx: width / 2
            readonly property real cy: height / 2
            readonly property real ex: width * 0.40
            // Top row (N/NE/NW) sits lower and bottom row (S/SE/SW) higher
            // than the horizontal ones — vertical reach trimmed 0.40 -> 0.36
            // (E/W have dy=0 so are unaffected).
            readonly property real ey: height * 0.36
            readonly property real baseSz: Math.round(Math.min(width, height) * 0.144)

            Repeater {
                model: win.mode === "arrows" ? win.dirs : []
                delegate: Item {
                    id: arrow
                    required property var modelData
                    readonly property bool isSel: win.arrowDir === modelData.name
                    width: parent.baseSz; height: parent.baseSz
                    x: parent.cx + modelData.dx * parent.ex - width / 2
                    y: parent.cy + modelData.dy * parent.ey - height / 2
                    transformOrigin: Item.Center
                    // NOTE: the Item is NOT rotated — only the Shape inside
                    // is. That keeps the drop shadow pointing straight DOWN
                    // like the centre ring's, instead of rotating with each
                    // arrow.
                    scale: isSel ? 2.1 : 1.0
                    opacity: isSel ? 1.0 : 0.55
                    Behavior on scale { NumberAnimation { duration: 180; easing.type: Easing.OutBack; easing.overshoot: 1.2 } }
                    Behavior on opacity { NumberAnimation { duration: 180 } }
                    // Lighter drop shadow (was #88000000), same light
                    // position as the centre ring.
                    LowShadow { target: arrowBody }
                    // Solid arrow (triangle head + thicker stem) pointing
                    // up; the Shape carries the per-direction rotation.
                    Item {
                    id: arrowBody
                    anchors.fill: parent
                    Shape {
                        anchors.fill: parent
                        transformOrigin: Item.Center
                        rotation: Math.atan2(modelData.dx, -modelData.dy) * 180 / Math.PI
                        ShapePath {
                            fillColor: win.arrowColor
                            strokeWidth: 0
                            startX: arrow.width * 0.50; startY: arrow.height * 0.06
                            PathLine { x: arrow.width * 0.84; y: arrow.height * 0.48 }
                            PathLine { x: arrow.width * 0.645; y: arrow.height * 0.48 }
                            PathLine { x: arrow.width * 0.645; y: arrow.height * 0.94 }
                            PathLine { x: arrow.width * 0.355; y: arrow.height * 0.94 }
                            PathLine { x: arrow.width * 0.355; y: arrow.height * 0.48 }
                            PathLine { x: arrow.width * 0.16; y: arrow.height * 0.48 }
                            PathLine { x: arrow.width * 0.50; y: arrow.height * 0.06 }
                        }
                    }
                    }
                }
            }

            // Centre target — a ring, highlighted when gaze is central.
            Item {
                id: centerDot
                readonly property bool isSel: win.arrowDir === ""
                width: parent.baseSz * 0.72; height: width
                x: parent.cx - width / 2
                y: parent.cy - height / 2
                transformOrigin: Item.Center
                scale: centerDot.isSel ? 2.1 : 1.0
                opacity: centerDot.isSel ? 1.0 : 0.55
                Behavior on scale { NumberAnimation { duration: 180; easing.type: Easing.OutBack } }
                Behavior on opacity { NumberAnimation { duration: 180 } }
                // Lighter drop shadow (was #88000000); light from higher
                // overhead: longer downward drop.
                LowShadow { target: centerBody }
                Rectangle {
                    id: centerBody
                    anchors.fill: parent
                    radius: width / 2
                    color: "transparent"
                    border.width: Math.max(4, width * 0.16)
                    border.color: win.centerColor
                    antialiasing: true
                }
            }
        }
    }

    // ============================== JUMP =============================== //
    // Gaze-jump landing flourish: a sonar ripple + a quick centre flash at
    // the snap point. Outside the fading content (and shown over a fully
    // transparent, un-frosted window). Replays whenever jumpTick changes.
    Item {
        id: jumpLayer
        anchors.fill: parent
        // Also while the ripple is still playing after the mode changed:
        // "Start Gaze move right after the jump" opens the arrows ~250 ms
        // into the 620 ms ripple, which used to cut it off mid-way.
        visible: win.mode === "jump" || jumpAnim.running
        // Single 0->1 progress drives the whole "target lock" flourish.
        property real a: 1
        NumberAnimation on a {
            id: jumpAnim
            running: false
            from: 0; to: 1; duration: 620; easing.type: Easing.OutCubic
        }
        // Water ripple progress: its own, gentler curve (OutCubic throws the
        // wave out too fast to read as water).
        property real w: 1
        NumberAnimation on w {
            id: waterAnim
            running: false
            from: 0; to: 1; duration: 545; easing.type: Easing.OutQuad
        }
        Connections {
            target: win
            function onJumpTickChanged() {
                jumpAnim.restart()
                if (win.rippleOn)
                    waterAnim.restart()
            }
        }

        // Water ripple over the screen snapshot (see ripple.frag). Drawn
        // only along the moving wave band, so it is invisible at rest.
        Image {
            id: rippleImg
            visible: false
            source: win.rippleSrc
            cache: false
            smooth: true
        }
        ShaderEffect {
            visible: win.rippleOn && waterAnim.running
            x: win.rippleX; y: win.rippleY
            width: win.rippleW; height: win.rippleH
            property variant source: rippleImg
            property real t: jumpLayer.w
            property real amp: win.rippleAmp
            property real radius: win.rippleRadius
            property point center: Qt.point(win.rippleCX, win.rippleCY)
            property size texSize: Qt.size(win.rippleTexW, win.rippleTexH)
            property color tint: win.jumpRingColor
            property real tintMix: win.rippleTintMix
            fragmentShader: "ripple.frag.qsb"
        }

        // Two expanding rings (the 2nd lags for a sonar feel), each with a
        // soft drop shadow. Hidden while the water ripple runs instead.
        Item {
            visible: !win.rippleOn
            readonly property real p: jumpLayer.a
            width: (70 + p * 300) * win.jumpUnit; height: width
            x: win.jumpX - width / 2; y: win.jumpY - height / 2
            opacity: 1 - p
            LowShadow {
                target: ring1
                color: "#80000000"
                blur: 0.8
                offsetY: 4 * win.jumpUnit
            }
            Rectangle {
                id: ring1
                anchors.fill: parent
                radius: width / 2
                color: "transparent"
                border.width: Math.max(2, 10 * (1 - parent.p)) * win.jumpUnit
                border.color: win.jumpRingColor
                antialiasing: true
            }
        }
        Item {
            visible: !win.rippleOn
            readonly property real p: Math.max(0, jumpLayer.a - 0.18) / 0.82
            width: (70 + p * 220) * win.jumpUnit; height: width
            x: win.jumpX - width / 2; y: win.jumpY - height / 2
            opacity: (jumpLayer.a > 0.18 ? 1 : 0) * (1 - p) * 0.8
            LowShadow {
                target: ring2
                color: "#80000000"
                blur: 0.8
                offsetY: 4 * win.jumpUnit
            }
            Rectangle {
                id: ring2
                anchors.fill: parent
                radius: width / 2
                color: "transparent"
                border.width: Math.max(1, 7 * (1 - parent.p)) * win.jumpUnit
                border.color: win.jumpRingColor
                antialiasing: true
            }
        }

        // Centre dot — pops then fades. Greyscale fill with a white rim.
        Item {
            width: 30 * win.jumpUnit; height: width
            x: win.jumpX - width / 2; y: win.jumpY - height / 2
            transformOrigin: Item.Center
            scale: 0.6 + jumpLayer.a * 1.0
            opacity: 1 - jumpLayer.a
            LowShadow {
                target: jumpDot
                color: "#80000000"
                blur: 0.9
                offsetY: 5 * win.jumpUnit
            }
            Rectangle {
                id: jumpDot
                anchors.fill: parent
                radius: width / 2
                color: win.jumpDotColor
                border.width: 3 * win.jumpUnit
                border.color: "#FFFFFF"
                antialiasing: true
            }
        }
    }

    // ============================== RING =============================== //
    // Cursor-follow ring during the glide (outside the fading content so it
    // stays crisp while the move runs), in pointerColor - by default the
    // same colour as the arrows / centre target.
    Item {
        anchors.fill: parent
        visible: win.mode === "ring"
        Rectangle {
            width: 60; height: 60; radius: 30
            x: win.ringX - 30; y: win.ringY - 30
            color: "transparent"
            border.width: 7
            border.color: win.pointerColor
            antialiasing: true
        }
    }
}
