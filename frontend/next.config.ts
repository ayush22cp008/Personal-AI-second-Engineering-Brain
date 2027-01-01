import type { NextConfig } from "next";
import { loadHostingConfig } from "./src/lib/hosting-config";

loadHostingConfig();
const nextConfig: NextConfig = {};

export default nextConfig;
