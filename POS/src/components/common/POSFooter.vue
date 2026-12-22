<template>
	<div
		ref="footerRoot"
		:class="footerClass"
		:style="footerStyle"
		@contextmenu.prevent
		@selectstart.prevent
	>
		<div class="footer-content" dir="ltr">
			<span class="footer-text">{{ footerText }}</span>
			<a
				:href="footerLink"
				target="_blank"
				rel="noopener noreferrer"
				class="footer-link"
			>
				{{ linkText }}
			</a>
		</div>
	</div>
</template>

<script setup>
import { ref, onMounted, onBeforeUnmount } from "vue";

// Hard-coded footer content
const footerText = "Powered by";
const linkText = "Ebkar Libya";
const footerLink = "https://ebkartms.com/en";
const footerRoot = ref(null);

const footerClass = "pos-footer-component";
const footerStyle = {
	padding: "3px 16px",
	backgroundColor: "#f8f9fa",
	borderTop: "1px solid #e0e0e0",
	textAlign: "center",
	fontSize: "12px",
	color: "#6b7280",
	zIndex: 100,
	userSelect: "none",
	position: "fixed",
	bottom: "0",
	left: "0",
	right: "0",
	width: "100%",
};

// Publish measured height so the page can keep the footer band clear (see POSSale.vue)
let sizeObserver = null;
const publishFooterHeight = () => {
	if (!footerRoot.value) return;
	const h = Math.ceil(footerRoot.value.getBoundingClientRect().height);
	if (h > 0) {
		document.documentElement.style.setProperty("--pos-footer-h", `${h}px`);
	}
};

onMounted(() => {
	publishFooterHeight();
	if (footerRoot.value && typeof ResizeObserver !== "undefined") {
		sizeObserver = new ResizeObserver(publishFooterHeight);
		sizeObserver.observe(footerRoot.value);
	}
});

onBeforeUnmount(() => {
	if (sizeObserver) sizeObserver.disconnect();
});
</script>

<style scoped>
/* Minimal scoped styles - main styles are injected dynamically */
.pos-footer-component {
	flex-shrink: 0;
	min-height: 24px;
	pointer-events: auto;
}
.footer-content {
	display: flex;
	align-items: center;
	justify-content: center;
	gap: 6px;
}
.footer-link {
	color: #3b82f6;
	text-decoration: none;
	font-weight: 600;
	transition: color 0.2s;
}
.footer-link:hover {
	color: #2563eb;
	text-decoration: underline;
}
</style>
