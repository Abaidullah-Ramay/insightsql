import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Self-contained server bundle only for the container image (the Dockerfile sets NEXT_OUTPUT_STANDALONE=1);
  // local `npm run start` uses the regular production server.
  output: process.env.NEXT_OUTPUT_STANDALONE === "1" ? "standalone" : undefined,
  poweredByHeader: false,
  reactStrictMode: true,
};

export default nextConfig;
