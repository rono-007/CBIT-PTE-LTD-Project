import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Azzurro Hotel Operations",
  description: "Autonomous 20-room hotel operations console",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body className="min-h-screen bg-[#141415] text-[#ededed] antialiased">
        {children}
      </body>
    </html>
  );
}
